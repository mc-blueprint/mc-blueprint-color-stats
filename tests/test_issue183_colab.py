"""Issue #183 Colab 束作成・取込み・台帳・notebook のオフライン単体テスト。"""

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from bench.issue182 import sampling
from bench.issue183 import colab_bundle
from PIL import Image

JST = timezone(timedelta(hours=9))


def _prep_png():
    arr = np.full((80, 100, 3), 90, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def _mask():
    m = np.zeros((80, 100), dtype=bool)
    m[20:60, 25:75] = True
    return m


def _sample_items():
    prep = _prep_png()
    m = _mask()
    return [
        {
            "key": "1/old/tree/0",
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "tree",
            "mask": m,
            "prep_bytes": prep,
        },
        {
            "key": "synth:1/old/tree/0:label_swap_far",
            "base_key": "1/old/tree/0",
            "operator": "label_swap_far",
            "seed_source": "calibration_correct",
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "sand",
            "mask": m,
            "prep_bytes": prep,
        },
    ]


def test_build_bundle_zip_clean_no_exif_and_deadline_guard(tmp_path):
    items = _sample_items()
    ok_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=JST)
    zip_path = tmp_path / "phase1_v2_bundle.zip"
    info = colab_bundle.build_bundle_zip(items, zip_path, now=ok_now)
    assert info["item_count"] == 2
    assert len(info["zip_sha256"]) == 64

    with zipfile.ZipFile(zip_path, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        sampling.assert_no_identifiers(manifest)
        assert manifest["prompt_version"] == "v2"
        assert manifest["item_count"] == 2
        for it in manifest["items"]:
            png_bytes = zf.read(it["image_file"])
            with Image.open(io.BytesIO(png_bytes)) as img:
                assert img.format == "PNG"
                assert len(img.getexif()) == 0

    # 期限超過（2026-12-28 JST）で拒否
    expired = datetime(2026, 12, 28, 0, 0, 0, tzinfo=JST)
    with pytest.raises(PermissionError):
        colab_bundle.build_bundle_zip(items, tmp_path / "expired.zip", now=expired)


def test_import_colab_results_verifies_hash_and_keys_and_evaluates(tmp_path):
    items = _sample_items()
    ok_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=JST)
    bundle_zip = tmp_path / "bundle.zip"
    info = colab_bundle.build_bundle_zip(items, bundle_zip, now=ok_now)
    cfg_hash = info["prompt_config_hash"]

    def _make_row(key, alias, verdict="wrong"):
        return {
            "key": key,
            "phase": "phase1_v2",
            "model_alias": alias,
            "prompt_config_hash": cfg_hash,
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "tree",
            "area_ratio": 0.25,
            "connected_components": 1,
            "ok": True,
            "error": None,
            "verdict_prob": 0.99,
            "response": {
                "observed_content": "テスト観察",
                "semantic_consistency": verdict,
                "over_detection": "none",
                "under_detection": "none",
                "boundary_accuracy": "accurate",
                "verdict": verdict,
                "confidence": "high",
                "reason_ja": "テスト理由",
            },
            "elapsed_sec": 2.5,
        }

    res_zip = tmp_path / "results.zip"
    with zipfile.ZipFile(res_zip, "w") as zf:
        zf.writestr("run-meta.json", json.dumps({
            "phase": "phase1_v2",
            "prompt_config_hash": cfg_hash,
            "models": [{"alias": "model_a"}, {"alias": "model_b"}],
        }))
        for alias in ("model_a", "model_b"):
            lines = [
                json.dumps(_make_row("1/old/tree/0", alias, "correct"), ensure_ascii=False),
                json.dumps(
                    _make_row("synth:1/old/tree/0:label_swap_far", alias, "wrong"),
                    ensure_ascii=False,
                ),
            ]
            zf.writestr(f"results-{alias}.jsonl", "\n".join(lines) + "\n")

    imported = colab_bundle.import_colab_results(
        res_zip,
        expected_keys=[it["key"] for it in items],
        expected_prompt_config_hash=cfg_hash,
    )
    assert set(imported["logs"]) == {"model_a", "model_b"}
    assert imported["logs"]["model_a"]["1/old/tree/0"]["vote_info"]["vote"] == "PASS_STRICT"
    vote_b = imported["logs"]["model_b"]["synth:1/old/tree/0:label_swap_far"]["vote_info"]["vote"]
    assert vote_b == "FAIL"

    # config_hash 不一致を拒否
    with pytest.raises(ValueError):
        colab_bundle.import_colab_results(
            res_zip,
            expected_keys=[it["key"] for it in items],
            expected_prompt_config_hash="0" * 64,
        )

    # キー欠落を拒否
    with pytest.raises(ValueError):
        colab_bundle.import_colab_results(
            res_zip,
            expected_keys=["1/old/tree/0", "synth:1/old/tree/0:label_swap_far", "2/old/tree/0"],
            expected_prompt_config_hash=cfg_hash,
        )


def test_record_bundle_ledger_and_notebook_safety(tmp_path):
    ok_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=JST)
    ledger_path = tmp_path / "cloud-retention-ledger.json"
    entry = colab_bundle.record_bundle_ledger(
        ledger_path,
        bundle_name="phase1_v2_bundle.zip",
        phase="phase1_v2",
        item_count=212,
        zip_bytes=123456,
        zip_sha256="a" * 64,
        prompt_config_hash="b" * 64,
        locations=["ubuntu-1-exp-dir", "windows-private-colab-dir"],
        now=ok_now,
    )
    assert entry["item_count"] == 212
    ledger_data = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger_data["entries"][0]["status"] == "created_lan_only"

    nb_path = Path(__file__).resolve().parents[1] / "bench/issue183/colab/vlm_judge_colab.ipynb"
    nb_text = nb_path.read_text(encoding="utf-8")
    nb = json.loads(nb_text)
    assert nb["nbformat"] == 4
    assert "drive.mount" not in nb_text
    assert "asset_id" not in nb_text
    nb_src = "".join("".join(c["source"]) for c in nb["cells"])
    assert nb_src.find("vllm==0.35.0") != -1
    assert "remote_vlm_worker" in nb_src
    assert "max_tokens=768" in nb_src
    assert "CLEANUP_OK" in nb_src
    assert "2ファイル" in nb_src


def test_import_colab_results_rejects_duplicate_missing_meta_and_all_failed(tmp_path):
    from bench.issue183 import remote_vlm_worker

    # Phase 1 実証設定（repo/revision/vLLM 引数）の一致を確認
    bf16 = {m["alias"]: m for m in remote_vlm_worker.MODEL_PROFILES["bf16"]}
    assert bf16["gemma4_31b"]["repo"] == "google/gemma-4-31B-it"
    assert bf16["gemma4_31b"]["revision"] == "842da3794eaa0b77d5f08bae87a17459d91ff475"
    assert bf16["qwen3_8_27b"]["repo"] == "Qwen/Qwen3.8-27B"
    assert bf16["qwen3_8_27b"]["revision"] == "37561816e66b5b9153b1b64c10968c18c1e6f4a0"

    cfg_hash = "eb2015b0e76c42dc1e23c3861761dbdba8fc3d57e9c2874ad41d1f24b65473ee"
    row_ok = {
        "key": "1/old/tree/0",
        "phase": "phase2_v2",
        "model_alias": "model_a",
        "prompt_config_hash": cfg_hash,
        "ok": True,
        "verdict_prob": 0.99,
        "response": {
            "observed_content": "樹木",
            "semantic_consistency": "correct",
            "over_detection": "none",
            "under_detection": "none",
            "boundary_accuracy": "accurate",
            "verdict": "correct",
            "confidence": "high",
            "reason_ja": "一致",
        },
    }

    # 重複キーを拒否
    dup_zip = tmp_path / "dup.zip"
    with zipfile.ZipFile(dup_zip, "w") as zf:
        zf.writestr("run-meta.json", json.dumps({
            "phase": "phase2_v2", "prompt_config_hash": cfg_hash, "models": [{"alias": "model_a"}],
        }))
        line = json.dumps(row_ok, ensure_ascii=False)
        zf.writestr("results-model_a.jsonl", f"{line}\n{line}\n")
    with pytest.raises(ValueError, match="重複キー"):
        colab_bundle.import_colab_results(
            dup_zip, expected_keys=["1/old/tree/0"], expected_prompt_config_hash=cfg_hash
        )

    # run-meta.json にモデル欠落を拒否
    miss_zip = tmp_path / "miss.zip"
    with zipfile.ZipFile(miss_zip, "w") as zf:
        zf.writestr("run-meta.json", json.dumps({
            "phase": "phase2_v2", "prompt_config_hash": cfg_hash, "models": [{"alias": "model_a"}],
        }))
        zf.writestr("results-model_a.jsonl", json.dumps(row_ok, ensure_ascii=False) + "\n")
        zf.writestr("results-model_b.jsonl", json.dumps(row_ok, ensure_ascii=False) + "\n")
    with pytest.raises(ValueError, match="run-meta.json にモデル情報が欠落"):
        colab_bundle.import_colab_results(
            miss_zip,
            expected_keys=["1/old/tree/0"],
            expected_prompt_config_hash=cfg_hash,
            model_aliases=["model_a", "model_b"],
        )

    # 全件 ok=False を拒否
    fail_zip = tmp_path / "allfail.zip"
    row_ng = {**row_ok, "ok": False, "response": None, "verdict_prob": None}
    with zipfile.ZipFile(fail_zip, "w") as zf:
        zf.writestr("run-meta.json", json.dumps({
            "phase": "phase2_v2", "prompt_config_hash": cfg_hash, "models": [{"alias": "model_a"}],
        }))
        zf.writestr("results-model_a.jsonl", json.dumps(row_ng, ensure_ascii=False) + "\n")
    with pytest.raises(ValueError, match="全件失敗"):
        colab_bundle.import_colab_results(
            fail_zip, expected_keys=["1/old/tree/0"], expected_prompt_config_hash=cfg_hash
        )


def test_build_phase2_bundle_extra_manifest_and_hash_consistency(tmp_path):
    items = [
        {
            "key": "4/old/tree/0",
            "image_number": 4,
            "stratum": "soil_grass",
            "stage": "final_role",
            "label": "tree",
            "mask": _mask(),
            "prep_bytes": _prep_png(),
        },
    ]
    ok_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=JST)
    p1_info = colab_bundle.build_bundle_zip(
        items, tmp_path / "p1.zip", phase="phase1_v2", prompt_version="v2", now=ok_now
    )
    p2_info = colab_bundle.build_bundle_zip(
        items,
        tmp_path / "p2.zip",
        phase="phase2_v2",
        prompt_version="v2",
        extra_manifest={
            "source_key_count": 2,
            "deduplicated_unit_count": 1,
            "holdout_seed": sampling.HOLD_SEED,
        },
        now=ok_now,
    )
    # Phase 2 でも prompt_config_hash は Phase 1 凍結値と完全一致する
    assert p2_info["prompt_config_hash"] == p1_info["prompt_config_hash"]
    with zipfile.ZipFile(tmp_path / "p2.zip", "r") as zf:
        m = json.loads(zf.read("manifest.json").decode("utf-8"))
        sampling.assert_no_identifiers(m)
        assert m["holdout_seed"] == sampling.HOLD_SEED
        assert m["deduplicated_unit_count"] == 1

