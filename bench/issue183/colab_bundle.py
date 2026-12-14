"""Issue #183 Colab 実行用の匿名化束（zip）作成・結果取込み・保持台帳記録モジュール。

- 束には番号キーとEXIF除去済み4パネルPNG・プロンプトv2・JSON Schemaのみを格納し、
  asset_id・原画像パス・URLを一切含めない。
- 期限ハードガード（2026-12-28 以降は外部向け束作成・送信を拒否）を適用する。
- Colab から回収した判定 JSONL の config_hash・キー集合を照合し、既存の Phase 1 集計へ流す。
"""

import argparse
import hashlib
import io
import json
import os
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from bench.issue182 import judge, render, sampling
from bench.issue183 import remote_vlm_worker, runner
from PIL import Image

COLAB_EXTERNAL_DEADLINE = remote_vlm_worker.CLOUD_SEND_DEADLINE
ORIGINAL_RETENTION_DEADLINE = "2026-12-31T18:43:00+09:00"
BUNDLE_FORMAT = "issue183-colab-bundle-v1"
SAFE_KEY_RE = re.compile(
    r"^(?:(?:synth|control):)?\d+/(?:raw|semantic|old|new|final_role)/[A-Za-z0-9_]+/\d+(?::[a-z_]+)?$"
)


def validate_outbound_payload(
    key, png_bytes, prompt, *, now=None, deadline=COLAB_EXTERNAL_DEADLINE
):
    """外部送信前に期限・キー形式・EXIF空・識別子非混入を検証し、PNGのSHA-256を返す。"""
    remote_vlm_worker.assert_within_deadline(now=now, deadline=deadline)
    if not isinstance(key, str) or not SAFE_KEY_RE.match(key):
        raise ValueError(f"外部送信に許可されないキー形式です: {key}")
    if not isinstance(png_bytes, (bytes, bytearray)) or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("送信画像はPNGバイト列である必要があります")
    with Image.open(io.BytesIO(png_bytes)) as img:
        if img.format != "PNG":
            raise ValueError("PNG形式以外の画像は送信できません")
        if len(img.getexif()) != 0:
            raise ValueError("EXIFメタデータが残っている画像は送信できません")
    sampling.assert_no_identifiers({"key": key, "prompt": prompt})
    return hashlib.sha256(png_bytes).hexdigest()


def build_bundle_zip(items, output_zip_path, *, phase="phase1_v2",
                     prompt_version="v2",
                     high_prob_threshold=runner.DEFAULT_HIGH_PROB_THRESHOLD,
                     extra_manifest=None,
                     include_worker=False,
                     now=None, deadline=COLAB_EXTERNAL_DEADLINE):
    """対象アイテム群から EXIF・識別子なしの 4パネルPNG 束（zip）を作成する。"""
    remote_vlm_worker.assert_within_deadline(now=now, deadline=deadline)
    prompt_spec = runner.frozen_prompt_spec(
        high_prob_threshold=high_prob_threshold,
        prompt_version=prompt_version,
        models={},
    )
    prompt_config_hash = prompt_spec["config_hash"]

    out_path = Path(output_zip_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    manifest_items = []
    with zipfile.ZipFile(out_path, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for idx, item in enumerate(items, start=1):
            key = item["key"]
            stats = render.mask_stats(item["mask"])
            png_bytes = render.render_four_panel(item["prep_bytes"], item["mask"])
            prompt = runner.build_prompt_for_version(
                item["label"],
                stage=item["stage"],
                area_ratio=stats["area_ratio"],
                connected_components=stats["connected_components"],
                prompt_version=prompt_version,
            )
            png_sha = validate_outbound_payload(
                key, png_bytes, prompt, now=now, deadline=deadline
            )
            image_file = f"images/{idx:04d}.png"
            zf.writestr(image_file, png_bytes)

            entry = {
                "index": idx,
                "image_file": image_file,
                "key": key,
                "image_number": int(item["image_number"]),
                "stratum": item["stratum"],
                "stage": item["stage"],
                "label": str(item["label"]),
                "area_ratio": round(stats["area_ratio"], 6),
                "connected_components": int(stats["connected_components"]),
                "png_sha256": png_sha,
                "prompt": prompt,
            }
            for opt in ("operator", "base_key", "seed_source"):
                if opt in item:
                    entry[opt] = item[opt]
            manifest_items.append(entry)

        manifest = {
            "format": BUNDLE_FORMAT,
            "phase": phase,
            "prompt_version": prompt_version,
            "prompt_config_hash": prompt_config_hash,
            "high_prob_threshold": float(high_prob_threshold),
            "external_delete_deadline": deadline,
            "original_retention_deadline": ORIGINAL_RETENTION_DEADLINE,
            "item_count": len(manifest_items),
            "response_schema": judge.JUDGE_RESPONSE_SCHEMA,
            "items": manifest_items,
        }
        if extra_manifest:
            manifest.update(extra_manifest)
        sampling.assert_no_identifiers(manifest)
        zf.writestr(
            "manifest.json",
            (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        if include_worker:
            worker_path = Path(__file__).with_name("remote_vlm_worker.py")
            zf.writestr("remote_vlm_worker.py", worker_path.read_bytes())

    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    zip_bytes = out_path.stat().st_size
    h = hashlib.sha256()
    with out_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    zip_sha = h.hexdigest()

    return {
        "bundle_name": out_path.name,
        "phase": phase,
        "prompt_version": prompt_version,
        "prompt_config_hash": prompt_config_hash,
        "item_count": len(manifest_items),
        "zip_bytes": zip_bytes,
        "zip_sha256": zip_sha,
    }


def _load_jsonl_from_text(text_data):
    rows = {}
    for line in text_data.splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        sampling.assert_no_identifiers(row)
        key = row["key"]
        if key in rows:
            raise ValueError(f"JSONL に重複キーが含まれています: {key}")
        rows[key] = row
    return rows


def import_colab_results(results_zip_path, *, expected_keys, expected_prompt_config_hash,
                         model_aliases=None,
                         high_prob_threshold=runner.DEFAULT_HIGH_PROB_THRESHOLD,
                         require_any_ok=True):
    """Colab から回収した判定結果 zip を照合・正規化して取り込む。"""
    expected_set = set(expected_keys)
    path = Path(results_zip_path)
    meta = None
    logs_by_model = {}

    with zipfile.ZipFile(path, mode="r") as zf:
        names = set(zf.namelist())
        if "run-meta.json" not in names:
            raise ValueError("結果zipに run-meta.json がありません")
        meta = json.loads(zf.read("run-meta.json").decode("utf-8"))
        sampling.assert_no_identifiers(meta)
        if meta.get("prompt_config_hash") != expected_prompt_config_hash:
            raise ValueError(
                f"prompt_config_hash が一致しません: "
                f"expected={expected_prompt_config_hash}, got={meta.get('prompt_config_hash')}"
            )
        meta_aliases = [m["alias"] for m in meta.get("models", ()) if isinstance(m, dict)]
        target_aliases = list(model_aliases) if model_aliases is not None else meta_aliases
        if not target_aliases:
            raise ValueError("取込み対象のモデル一覧が空です")
        missing_meta = [a for a in target_aliases if a not in meta_aliases]
        if missing_meta:
            raise ValueError(f"run-meta.json にモデル情報が欠落しています: {missing_meta}")

        for alias in target_aliases:
            fname = f"results-{alias}.jsonl"
            if fname not in names:
                raise ValueError(f"結果zipに {fname} がありません")
            raw_rows = _load_jsonl_from_text(zf.read(fname).decode("utf-8"))
            got_keys = set(raw_rows)
            missing = expected_set - got_keys
            extra = got_keys - expected_set
            if missing or extra:
                raise ValueError(
                    f"モデル {alias} のキー集合が不一致です: "
                    f"missing={len(missing)}, extra={len(extra)}"
                )
            normalized = {}
            ok_count = 0
            for key, row in raw_rows.items():
                if row.get("prompt_config_hash") != expected_prompt_config_hash:
                    raise ValueError(f"行 {key} の prompt_config_hash が不一致です")
                if row.get("ok"):
                    ok_count += 1
                vote_info = (
                    judge.normalize_vote(
                        row["response"],
                        verdict_prob=row.get("verdict_prob"),
                        high_prob_threshold=high_prob_threshold,
                    )
                    if row.get("ok")
                    else judge.normalize_vote(None)
                )
                normalized[key] = {**row, "vote_info": vote_info}
            if require_any_ok and expected_set and ok_count == 0:
                raise ValueError(f"モデル {alias} の推論結果が全件失敗（ok=0）です")
            logs_by_model[alias] = normalized

    return {"meta": meta, "logs": logs_by_model}


def record_bundle_ledger(ledger_path, *, bundle_name, phase, item_count,
                         zip_bytes, zip_sha256, prompt_config_hash,
                         locations, status="created_lan_only",
                         deleted_at=None, residual_files_count=None,
                         now=None, deadline=COLAB_EXTERNAL_DEADLINE):
    """派生画像束の作成・転送・削除を cloud-retention-ledger.json に記録する。"""
    remote_vlm_worker.assert_within_deadline(now=now, deadline=deadline)
    now_iso = (now if now is not None else datetime.now(UTC)).isoformat()
    entry = {
        "kind": "colab_image_bundle",
        "bundle_name": bundle_name,
        "phase": phase,
        "item_count": int(item_count),
        "zip_bytes": int(zip_bytes),
        "zip_sha256": zip_sha256,
        "prompt_config_hash": prompt_config_hash,
        "locations": list(locations),
        "status": status,
        "external_delete_deadline": deadline,
        "original_retention_deadline": ORIGINAL_RETENTION_DEADLINE,
        "recorded_at": now_iso,
        "deleted_at": deleted_at,
        "residual_files_count": residual_files_count,
    }
    sampling.assert_no_identifiers(entry)

    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = {"format": "issue183-cloud-retention-ledger-v1", "entries": []}
    data["entries"].append(entry)
    sampling.assert_no_identifiers(data)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return entry


def slice_bundle_zip(input_zip_path, output_zip_path, *, limit=3,
                     phase="phase2_v2_smoke3", include_worker=False,
                     now=None, deadline=COLAB_EXTERNAL_DEADLINE):
    """既存束 zip から先頭 limit 件のアイテムと対応 PNG のみを切り出して新束 zip を作る。"""
    remote_vlm_worker.assert_within_deadline(now=now, deadline=deadline)
    if int(limit) <= 0:
        raise ValueError("limit は 1 以上の整数を指定してください")
    in_path = Path(input_zip_path)
    out_path = Path(output_zip_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(in_path, mode="r") as zin:
        manifest = json.loads(zin.read("manifest.json").decode("utf-8"))
        sampling.assert_no_identifiers(manifest)
        src_items = manifest.get("items") or []
        if len(src_items) < int(limit):
            raise ValueError(
                f"元束の件数（{len(src_items)}）が指定 limit（{limit}）未満です"
            )
        sliced_items = src_items[: int(limit)]
        sliced_keys = {it["key"] for it in sliced_items}
        new_manifest = dict(manifest)
        new_manifest["phase"] = phase
        new_manifest["created_at"] = (now if now is not None else datetime.now(UTC)).isoformat()
        new_manifest["item_count"] = len(sliced_items)
        new_manifest["items"] = sliced_items
        if isinstance(new_manifest.get("units"), list):
            new_manifest["units"] = [
                u for u in new_manifest["units"] if u.get("canonical_key") in sliced_keys
            ]
            new_manifest["deduplicated_unit_count"] = len(new_manifest["units"])
        sampling.assert_no_identifiers(new_manifest)

        with zipfile.ZipFile(out_path, mode="w", compression=zipfile.ZIP_STORED) as zout:
            for it in sliced_items:
                png_bytes = zin.read(it["image_file"])
                png_sha = validate_outbound_payload(
                    it["key"], png_bytes, it["prompt"], now=now, deadline=deadline
                )
                if it.get("png_sha256") and it["png_sha256"] != png_sha:
                    raise ValueError(f"PNG SHA-256 不一致: {it['key']}")
                zout.writestr(it["image_file"], png_bytes)
            zout.writestr(
                "manifest.json",
                json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n",
            )
            if include_worker:
                worker_path = Path(__file__).resolve().parent / "remote_vlm_worker.py"
                zout.writestr("remote_vlm_worker.py", worker_path.read_bytes())

    zip_sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    return {
        "output_zip": str(out_path),
        "bundle_name": out_path.name,
        "phase": phase,
        "prompt_config_hash": new_manifest["prompt_config_hash"],
        "item_count": len(sliced_items),
        "zip_bytes": out_path.stat().st_size,
        "zip_sha256": zip_sha,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Issue #183 Colab 束作成・取込みツール")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build-phase1")
    p_build.add_argument("--manifest", required=True)
    p_build.add_argument("--number-map", required=True)
    p_build.add_argument("--review-md", required=True)
    p_build.add_argument("--remaining-keys", required=True)
    p_build.add_argument("--output-zip", required=True)
    p_build.add_argument("--prompt-version", choices=runner.PROMPT_VERSIONS, default="v2")
    p_build.add_argument("--include-worker", action="store_true")
    p_build.add_argument("--host", default="ubuntu-1")

    p_imp = sub.add_parser("import-phase1")
    p_imp.add_argument("--results-zip", required=True)
    p_imp.add_argument("--bundle-zip", required=True)
    p_imp.add_argument("--review-md", required=True)
    p_imp.add_argument("--model-a", required=True)
    p_imp.add_argument("--model-b", required=True)
    p_imp.add_argument("--summary-out", required=True)

    p_b2 = sub.add_parser("build-phase2")
    p_b2.add_argument("--manifest", required=True)
    p_b2.add_argument("--remaining-keys", required=True)
    p_b2.add_argument("--output-zip", required=True)
    p_b2.add_argument("--expected-prompt-config-hash", default=None)
    p_b2.add_argument("--prompt-version", choices=runner.PROMPT_VERSIONS, default="v2")
    p_b2.add_argument("--include-worker", action="store_true")
    p_b2.add_argument("--host", default="ubuntu-1")

    p_imp2 = sub.add_parser("import-phase2")
    p_imp2.add_argument("--results-zip", required=True)
    p_imp2.add_argument("--bundle-zip", required=True)
    p_imp2.add_argument("--number-map", required=True)
    p_imp2.add_argument("--model-a", required=True)
    p_imp2.add_argument("--model-b", required=True)
    p_imp2.add_argument("--summary-out", required=True)
    p_imp2.add_argument("--holdout-keys-out", required=True)
    p_imp2.add_argument("--holdout-truth-out", required=True)

    p_slice = sub.add_parser("slice-bundle", help="既存束 zip から先頭 N 件を切り出す")
    p_slice.add_argument("--input-zip", required=True)
    p_slice.add_argument("--output-zip", required=True)
    p_slice.add_argument("--limit", type=int, default=3)
    p_slice.add_argument("--phase", default="phase2_v2_smoke3")
    p_slice.add_argument("--include-worker", action="store_true")
    p_slice.add_argument("--ledger", default=None, help="LAN 内作成を記録する台帳 JSON パス")

    args = parser.parse_args(argv)

    if args.cmd == "build-phase1":
        remote_vlm_worker.assert_within_deadline()
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        number_map = json.loads(Path(args.number_map).read_text(encoding="utf-8"))
        samples_by_num = {int(s["number"]): s for s in manifest["samples"]}
        calib_keys = [
            k for k in number_map["keys"] if runner.parse_key(k)["image_number"] in (1, 2)
        ]
        human_map = runner.parse_human_review(
            Path(args.review_md).read_text(encoding="utf-8"), calib_keys
        )
        remaining_keys = [
            ln.strip()
            for ln in Path(args.remaining_keys).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]

        from bench.issue122 import runtime
        db = runtime.database()
        with runner.open_readonly_session(db) as session:
            bundles = {}
            for num in (1, 2):
                bundles[num] = runner.load_image_regions_readonly(
                    session, samples_by_num[num], host=args.host
                )
            calib_items = []
            calib_correct_seeds = []
            for key in calib_keys:
                num = runner.parse_key(key)["image_number"]
                reg = bundles[num]["regions"][key]
                calib_items.append({**reg, "prep_bytes": bundles[num]["prep_bytes"]})
                if human_map[key] == "正しい":
                    calib_correct_seeds.append({
                        "key": key,
                        "image_number": num,
                        "stratum": reg["stratum"],
                        "stage": reg["stage"],
                        "label": reg["label"],
                    })

            rem_nums = sorted({runner.parse_key(k)["image_number"] for k in remaining_keys})
            for num in rem_nums:
                if num not in bundles:
                    bundles[num] = runner.load_image_regions_readonly(
                        session, samples_by_num[num], host=args.host
                    )
            rem_records = []
            for key in remaining_keys:
                num = runner.parse_key(key)["image_number"]
                reg = bundles[num]["regions"][key]
                rem_records.append({
                    "key": key,
                    "image_number": num,
                    "stratum": reg["stratum"],
                    "stage": reg["stage"],
                    "label": reg["label"],
                    "mask_sha256": reg["mask_sha256"],
                    "input_sha256": reg["input_sha256"],
                })
            rem_units = sampling.deduplicate_units(rem_records)
            for u in rem_units:
                reg = bundles[u["image_number"]]["regions"][u["canonical_key"]]
                u["area_ratio"] = render.mask_stats(reg["mask"])["area_ratio"]

            seeds = runner.select_synthetic_seeds(
                calib_correct_seeds, rem_units, seed=runner.SYNTH_SEED
            )

            def get_mask(seed):
                return bundles[seed["image_number"]]["regions"][seed["key"]]["mask"]

            def get_donor(seed):
                regs = bundles[seed["image_number"]]["regions"]
                for other_key in sorted(regs):
                    other = regs[other_key]
                    if other["label"] != seed["label"] and other["stage"] == seed["stage"]:
                        return other["mask"]
                return None

            synth_cases, _skipped = runner.generate_synthetic_cases(seeds, get_mask, get_donor)
            all_items = list(calib_items)
            for case in synth_cases:
                all_items.append({
                    "key": case["case_id"],
                    "base_key": case["base_key"],
                    "image_number": case["image_number"],
                    "stratum": case["stratum"],
                    "stage": case["stage"],
                    "label": case["label"],
                    "operator": case["operator"],
                    "seed_source": case["seed_source"],
                    "mask": case["mask"],
                    "prep_bytes": bundles[case["image_number"]]["prep_bytes"],
                })
            session.rollback()

        info = build_bundle_zip(
            all_items,
            args.output_zip,
            phase=f"phase1_{args.prompt_version}",
            prompt_version=args.prompt_version,
            include_worker=args.include_worker,
        )
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    if args.cmd == "import-phase1":
        with zipfile.ZipFile(args.bundle_zip, "r") as zf:
            b_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        b_items = b_manifest["items"]
        expected_keys = [it["key"] for it in b_items]
        imported = import_colab_results(
            args.results_zip,
            expected_keys=expected_keys,
            expected_prompt_config_hash=b_manifest["prompt_config_hash"],
            model_aliases=[args.model_a, args.model_b],
        )
        calib_items = [it for it in b_items if not it["key"].startswith(("synth:", "control:"))]
        synth_items = [it for it in b_items if it["key"].startswith(("synth:", "control:"))]
        calib_keys = [it["key"] for it in calib_items]
        human_map = runner.parse_human_review(
            Path(args.review_md).read_text(encoding="utf-8"), calib_keys
        )
        stages_by_img_label = {}
        for it in calib_items:
            key_pair = (it["image_number"], it["label"])
            stages_by_img_label.setdefault(key_pair, set()).add(it["stage"])
        calib_meta = [
            {
                "key": it["key"],
                "image_number": it["image_number"],
                "stratum": it["stratum"],
                "stage": it["stage"],
                "label": it["label"],
                "human_verdict": human_map[it["key"]],
                "old_only": (
                    it["stage"] == "old"
                    and "new" not in stages_by_img_label[(it["image_number"], it["label"])]
                ),
            }
            for it in calib_items
        ]
        synth_meta = [{**it, "case_id": it["key"]} for it in synth_items]
        report = runner.evaluate_phase1(
            calib_meta,
            synth_meta,
            imported["logs"][args.model_a],
            imported["logs"][args.model_b],
        )
        out = {
            "prompt_config_hash": b_manifest["prompt_config_hash"],
            "gpu_name": imported["meta"].get("gpu_name"),
            "gpu_vram_gib": imported["meta"].get("gpu_vram_gib"),
            "precision_mode": imported["meta"].get("precision_mode"),
            "models": imported["meta"].get("models", []),
            "eval_0.90": report,
        }
        sampling.assert_no_identifiers(out)
        Path(args.summary_out).write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if args.cmd == "slice-bundle":
        info = slice_bundle_zip(
            args.input_zip,
            args.output_zip,
            limit=args.limit,
            phase=args.phase,
            include_worker=args.include_worker,
        )
        if args.ledger:
            record_bundle_ledger(
                args.ledger,
                bundle_name=info["bundle_name"],
                phase=info["phase"],
                item_count=info["item_count"],
                zip_bytes=info["zip_bytes"],
                zip_sha256=info["zip_sha256"],
                prompt_config_hash=info["prompt_config_hash"],
                locations=["windows-private-colab-dir"],
                status="created_lan_only",
            )
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    if args.cmd == "build-phase2":
        remote_vlm_worker.assert_within_deadline()
        exp_hash = args.expected_prompt_config_hash
        if exp_hash:
            spec_hash = runner.frozen_prompt_spec(
                prompt_version=args.prompt_version
            )["config_hash"]
            if spec_hash != exp_hash:
                raise ValueError(
                    f"prompt_config_hash が凍結値と不一致です: "
                    f"expected={exp_hash}, got={spec_hash}"
                )
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        samples_by_num = {int(s["number"]): s for s in manifest["samples"]}
        remaining_raw = Path(args.remaining_keys).read_bytes()
        remaining_sha = hashlib.sha256(remaining_raw).hexdigest()
        remaining_keys = [
            ln.strip()
            for ln in remaining_raw.decode("utf-8").splitlines()
            if ln.strip()
        ]

        from bench.issue122 import runtime
        db = runtime.database()
        with runner.open_readonly_session(db) as session:
            rem_nums = sorted({runner.parse_key(k)["image_number"] for k in remaining_keys})
            bundles = {}
            for num in rem_nums:
                bundles[num] = runner.load_image_regions_readonly(
                    session, samples_by_num[num], host=args.host
                )
            rem_records = []
            for key in remaining_keys:
                num = runner.parse_key(key)["image_number"]
                reg = bundles[num]["regions"][key]
                rem_records.append({
                    "key": key,
                    "image_number": num,
                    "stratum": reg["stratum"],
                    "stage": reg["stage"],
                    "label": reg["label"],
                    "mask_sha256": reg["mask_sha256"],
                    "input_sha256": reg["input_sha256"],
                })
            units = sampling.deduplicate_units(rem_records)
            items = []
            for unit in units:
                num = unit["image_number"]
                reg = bundles[num]["regions"][unit["canonical_key"]]
                items.append({
                    "key": unit["canonical_key"],
                    "image_number": num,
                    "stratum": unit["stratum"],
                    "stage": unit["stage_group"],
                    "label": unit["label"],
                    "mask": reg["mask"],
                    "prep_bytes": bundles[num]["prep_bytes"],
                })
            session.rollback()

        info = build_bundle_zip(
            items,
            args.output_zip,
            phase=f"phase2_{args.prompt_version}",
            prompt_version=args.prompt_version,
            include_worker=args.include_worker,
            extra_manifest={
                "source_key_count": len(remaining_keys),
                "source_keys_sha256": remaining_sha,
                "deduplicated_unit_count": len(units),
                "holdout_seed": sampling.HOLD_SEED,
                "holdout_quotas": sampling.DEFAULT_QUOTAS,
                "holdout_strata": list(sampling.DEFAULT_STRATA),
                "units": units,
            },
        )
        info["source_key_count"] = len(remaining_keys)
        info["source_keys_sha256"] = remaining_sha
        info["deduplicated_unit_count"] = len(units)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    if args.cmd == "import-phase2":
        with zipfile.ZipFile(args.bundle_zip, "r") as zf:
            b_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        units = b_manifest["units"]
        expected_keys = [u["canonical_key"] for u in units]
        imported = import_colab_results(
            args.results_zip,
            expected_keys=expected_keys,
            expected_prompt_config_hash=b_manifest["prompt_config_hash"],
            model_aliases=[args.model_a, args.model_b],
        )
        number_map = json.loads(Path(args.number_map).read_text(encoding="utf-8"))
        html_map = runner.build_html_map(number_map)
        summary, holdout = runner.evaluate_phase2(
            units,
            imported["logs"][args.model_a],
            imported["logs"][args.model_b],
            high_prob_threshold=b_manifest["high_prob_threshold"],
            seed=b_manifest.get("holdout_seed", sampling.HOLD_SEED),
        )
        out = {
            "prompt_config_hash": b_manifest["prompt_config_hash"],
            "gpu_name": imported["meta"].get("gpu_name"),
            "gpu_vram_gib": imported["meta"].get("gpu_vram_gib"),
            "precision_mode": imported["meta"].get("precision_mode"),
            "models": imported["meta"].get("models", []),
            "phase2": summary,
        }
        sampling.assert_no_identifiers(out)
        Path(args.summary_out).write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        blind_text = runner.format_holdout_blind_text(holdout, html_map)
        Path(args.holdout_keys_out).write_text(blind_text, encoding="utf-8")
        Path(args.holdout_truth_out).write_text(
            json.dumps({"seed": holdout["seed"], "selected_units": holdout["selected_units"]},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if args.cmd == "slice-bundle":
        info = slice_bundle_zip(
            args.input_zip,
            args.output_zip,
            limit=args.limit,
            phase=args.phase,
            include_worker=args.include_worker,
        )
        if args.ledger:
            record_bundle_ledger(
                args.ledger,
                bundle_name=info["bundle_name"],
                phase=info["phase"],
                item_count=info["item_count"],
                zip_bytes=info["zip_bytes"],
                zip_sha256=info["zip_sha256"],
                prompt_config_hash=info["prompt_config_hash"],
                locations=["windows-private-colab-dir"],
                status="created_lan_only",
            )
        print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
