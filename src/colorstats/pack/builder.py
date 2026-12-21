"""検証済み固定snapshotから正本スキーマ準拠の配色パックv1を決定的に構築する。"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from itertools import combinations
from pathlib import Path
from typing import Any

import duckdb

from colorstats.pack.validate import (
    validate_colorpack_json,
    validate_snapshot_for_pack,
)
from colorstats.stats.dataset_stats import (
    ACHROMATIC_CHROMA_THRESHOLD,
    DEFAULT_VOCABULARY,
    _support_metrics,
    _when_hierarchy,
    summarize_dataset_snapshot,
)
from colorstats.stats.licenses import selected_license
from colorstats.stats.snapshot import canonical

FORMAT_VERSION = 1
DEFAULT_PACK_VERSION = "1.0.0"
DEFAULT_REPOSITORY = "https://github.com/mc-blueprint/mc-blueprint-color-stats"
DEFAULT_MIN_SUBJECTS = 10
DEFAULT_MIN_N_EFF = 10.0

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_ANNOTATION_ATTRIBUTIONS: dict[str, list[dict[str, str]]] = {
    "coco_stuff_164k": [
        {
            "source": "COCO Consortium",
            "author": "COCO Consortium",
            "license": "cc-by-4.0",
            "url": "https://cocodataset.org/",
        },
        {
            "source": "COCO-Stuff",
            "author": "Holger Caesar, Jasper Uijlings, Vittorio Ferrari",
            "license": "cc-by-4.0",
            "url": "https://github.com/nightrome/cocostuff",
        },
    ],
    "open_images_v7": [
        {
            "source": "Open Images V7",
            "author": "Google LLC",
            "license": "cc-by-4.0",
            "url": "https://storage.googleapis.com/openimages/web/index.html",
        },
    ],
}


@dataclass(frozen=True)
class PackBuildResult:
    """配色パックv1の構築結果と支持範囲レポート。"""

    pack: dict[str, Any]
    pack_json: str
    support_report: dict[str, Any]
    manifest: dict[str, Any]


def load_canonical_vocabulary(vocabulary_path: Path | None = None) -> dict[str, Any]:
    """指定パスまたはmcblueprint同梱の正本語彙JSONを読み込む。"""
    if vocabulary_path is not None:
        return json.loads(vocabulary_path.read_text(encoding="utf-8"))
    try:
        resource = resources.files("mcblueprint").joinpath("data", "colorpack-vocabulary.json")
        if resource.is_file():
            return json.loads(resource.read_text(encoding="utf-8"))
    except (ModuleNotFoundError, FileNotFoundError):
        pass
    return DEFAULT_VOCABULARY


def _compute_gated_material_priors(
    per_asset_role_mat_areas: dict[str, dict[str, dict[str, float]]],
    asset_subjects: dict[str, str],
    asset_whens: dict[str, list[dict[str, str]]],
    role_order: list[str],
    allowed_materials: set[str],
    *,
    min_subjects: int,
    min_n_eff: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """直接支持ゲート通過材質のみを採用して再正規化した materialPrior を算出する。"""
    rank = {role: idx for idx, role in enumerate(role_order)}
    grouped: dict[tuple[str, str], dict[str, list[dict[str, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    mat_subject_counts: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    when_lookup: dict[str, dict[str, str]] = {}

    for aid in sorted(per_asset_role_mat_areas):
        sid = asset_subjects.get(aid)
        if not sid:
            continue
        whens = asset_whens.get(aid) or [{}]
        for role, mat_areas in sorted(per_asset_role_mat_areas[aid].items()):
            if role not in rank:
                continue
            valid_areas = {
                m: float(area)
                for m, area in mat_areas.items()
                if m in allowed_materials and math.isfinite(area) and area > 0.0
            }
            total_area = math.fsum(valid_areas.values())
            if total_area <= 0.0:
                continue
            ratios = {m: area / total_area for m, area in sorted(valid_areas.items())}
            for w in whens:
                w_key = canonical(w)
                when_lookup[w_key] = w
                grouped[(w_key, role)][sid].append(ratios)
                for m in ratios:
                    mat_subject_counts[(w_key, role, m)][sid] += 1

    by_when_roles: dict[str, dict[str, dict[str, float]]] = defaultdict(dict)
    adopted_report: dict[str, Any] = {}

    for (w_key, role), subj_dict in sorted(
        grouped.items(), key=lambda item: (item[0][0], rank[item[0][1]])
    ):
        all_mats = sorted({m for rows in subj_dict.values() for row in rows for m in row})
        passing_mats: list[str] = []
        for m in all_mats:
            metrics = _support_metrics(mat_subject_counts[(w_key, role, m)])
            if metrics["subjects"] >= min_subjects and metrics["nEff"] >= min_n_eff:
                passing_mats.append(m)
        if not passing_mats:
            continue

        num_subjects = len(subj_dict)
        raw_probs: dict[str, float] = {}
        for m in passing_mats:
            subj_means = [
                math.fsum(row.get(m, 0.0) for row in subj_dict[sid]) / len(subj_dict[sid])
                for sid in sorted(subj_dict)
            ]
            val = math.fsum(subj_means) / num_subjects
            if val > 0.0:
                raw_probs[m] = val
        norm_total = math.fsum(raw_probs.values())
        if norm_total <= 0.0:
            continue

        probs = {
            m: round(val / norm_total, 8)
            for m, val in sorted(raw_probs.items())
            if val > 0.0
        }
        diff = 1.0 - math.fsum(probs.values())
        if probs and abs(diff) > 0.0:
            top_mat = max(probs, key=lambda k: (probs[k], k))
            probs[top_mat] = round(probs[top_mat] + diff, 8)

        by_when_roles[w_key][role] = probs
        if w_key == canonical({}):
            for m, prob in probs.items():
                metrics = _support_metrics(mat_subject_counts[(w_key, role, m)])
                adopted_report[f"{role}:{m}"] = {**metrics, "ratio": prob}

    material_priors = [
        {"when": when_lookup[w_key], "roles": roles}
        for w_key, roles in sorted(by_when_roles.items())
        if roles
    ]
    return material_priors, adopted_report


def _compute_chromatic_relation_support(
    per_asset_role_colors: dict[str, dict[str, list[tuple[float, float, float]]]],
    asset_subjects: dict[str, str],
    asset_whens: dict[str, list[dict[str, str]]],
    role_order: list[str],
    *,
    achromatic_threshold: float = ACHROMATIC_CHROMA_THRESHOLD,
) -> dict[tuple[str, tuple[str, str]], dict[str, Any]]:
    """全 when 条件の (when, pair) について有彩色支持数（subjects, nEff）を算出する。"""
    rank = {role: idx for idx, role in enumerate(role_order)}
    chromatic_subjects: dict[tuple[str, tuple[str, str]], Counter[str]] = defaultdict(Counter)

    for aid in sorted(per_asset_role_colors):
        sid = asset_subjects.get(aid)
        if not sid:
            continue
        role_map = per_asset_role_colors[aid]
        present_roles = sorted(
            [r for r in role_map if r in rank and role_map[r]],
            key=rank.__getitem__,
        )
        whens = asset_whens.get(aid) or [{}]
        for first, second in combinations(present_roles, 2):
            obs_a = role_map[first]
            obs_b = role_map[second]
            if len(obs_a) != 1 or len(obs_b) != 1:
                continue
            _, aa, ba = obs_a[0]
            _, ab, bb = obs_b[0]
            if min(math.hypot(aa, ba), math.hypot(ab, bb)) <= achromatic_threshold:
                continue
            for w in whens:
                chromatic_subjects[(canonical(w), (first, second))][sid] += 1

    return {key: _support_metrics(counts) for key, counts in chromatic_subjects.items()}


def _extract_attributions_and_licenses(
    eligible_assets: dict[str, dict[str, Any]],
    prov_by_asset: dict[str, dict[str, Any]],
    dataset_config: dict[str, Any] | None,
) -> tuple[dict[str, int], list[dict[str, str]]]:
    """適格資産とデータセット注釈から重複排除・決定的ソート済みのlicensesとattributionsを構築する。"""
    license_counts: Counter[str] = Counter()
    seen_attrs: set[tuple[str, str, str, str]] = set()
    attributions: list[dict[str, str]] = []
    detected_datasets: set[str] = set()
    used_open_images_join = False

    def add_attr(source: str, author: str, lic: str, url: str) -> None:
        key = (lic, source, author, url)
        if key not in seen_attrs:
            seen_attrs.add(key)
            attributions.append(
                {"source": source, "author": author, "license": lic, "url": url}
            )

    for aid in sorted(eligible_assets):
        adata = eligible_assets[aid]["data"]
        pdata = prov_by_asset.get(aid) or {}
        raw_lic = (adata.get("d15_license") or {}).get("source") or pdata.get("license") or ""
        lic = selected_license(str(raw_lic))
        if not lic:
            raise ValueError(f"asset {aid}: ライセンスが特定できません")
        license_counts[lic] += 1

        policy = pdata.get("policy") or {}
        ds_name = policy.get("dataset") or pdata.get("site")
        if isinstance(ds_name, str) and ds_name:
            detected_datasets.add(ds_name)
        if policy.get("attribution_source") == "open_images_v7_offline_join":
            used_open_images_join = True

        if lic.startswith("cc-by-"):
            raw_author = pdata.get("author") or (adata.get("quality") or {}).get("author") or ""
            author = str(raw_author).strip()
            url = str(pdata.get("url") or "").strip()
            source_name = str(pdata.get("site") or "source").strip()
            if not author or not url:
                raise ValueError(f"asset {aid}: CC BY 資産の個別帰属（author/url）が不足しています")
            add_attr(source_name, author, lic, url)

    ds_prov = (dataset_config or {}).get("provenance") or {}
    cfg_attrs = list(ds_prov.get("attributions") or [])
    if cfg_attrs:
        for item in cfg_attrs:
            add_attr(
                str(item["source"]).strip(),
                str(item["author"]).strip(),
                selected_license(str(item["license"])),
                str(item["url"]).strip(),
            )
    else:
        for ds_name in sorted(detected_datasets):
            for item in DEFAULT_ANNOTATION_ATTRIBUTIONS.get(ds_name, []):
                add_attr(item["source"], item["author"], item["license"], item["url"])
        if used_open_images_join:
            for item in DEFAULT_ANNOTATION_ATTRIBUTIONS["open_images_v7"]:
                add_attr(item["source"], item["author"], item["license"], item["url"])

    attributions.sort(key=lambda a: (a["license"], a["source"], a["author"], a["url"]))

    licenses: dict[str, int] = dict(sorted(license_counts.items()))
    for attr in attributions:
        licenses.setdefault(attr["license"], 0)
    licenses = dict(sorted(licenses.items()))

    return licenses, attributions


def build_colorpack(
    snapshot_dir: Path,
    expected_hash: str,
    *,
    commit_sha: str,
    pack_version: str = DEFAULT_PACK_VERSION,
    repository: str = DEFAULT_REPOSITORY,
    dataset_config: dict[str, Any] | None = None,
    vocabulary: dict[str, Any] | None = None,
    min_subjects: int = DEFAULT_MIN_SUBJECTS,
    min_n_eff: float = DEFAULT_MIN_N_EFF,
    session: Any = None,
) -> PackBuildResult:
    """検証済み固定snapshotから正本スキーマ準拠の配色パックv1を決定的に構築する。"""
    if not HEX64_RE.fullmatch(expected_hash):
        raise ValueError(f"snapshot_id は64桁小文字16進である必要があります: {expected_hash}")
    if not HEX40_RE.fullmatch(commit_sha):
        raise ValueError(f"commit_sha は40桁小文字16進である必要があります: {commit_sha}")

    manifest = validate_snapshot_for_pack(snapshot_dir, expected_hash)
    vocab = vocabulary or load_canonical_vocabulary()
    role_order = list(vocab["roleParts"].keys())
    allowed_materials = set(vocab["materials"])
    rank = {role: idx for idx, role in enumerate(role_order)}
    class_mapping = (dataset_config or {}).get("class_mapping") or {}

    summary = summarize_dataset_snapshot(
        snapshot_dir,
        expected_hash,
        dataset_config=dataset_config,
        vocabulary=vocab,
        min_subjects=min_subjects,
        min_n_eff=min_n_eff,
    )

    root = Path(snapshot_dir)
    with duckdb.connect(config={"threads": 1}) as db:
        for table in ("assets", "provenance", "regions", "groups"):
            db.read_parquet(str(root / f"{table}.parquet")).create_view(table)
        asset_rows = db.execute(
            "SELECT id, domain, subject_id, eligible, data FROM assets WHERE eligible ORDER BY id"
        ).fetchall()
        prov_rows = db.execute(
            "SELECT asset_id, data FROM provenance ORDER BY asset_id"
        ).fetchall()
        group_rows = db.execute(
            "SELECT asset_id, role, data FROM groups WHERE eligible ORDER BY asset_id, role"
        ).fetchall()
        region_rows = db.execute(
            "SELECT asset_id, data FROM regions ORDER BY asset_id, id"
        ).fetchall()

    prov_by_asset = {aid: json.loads(data) for aid, data in prov_rows}
    eligible_assets: dict[str, dict[str, Any]] = {}
    asset_subjects: dict[str, str] = {}
    asset_whens: dict[str, list[dict[str, str]]] = {}

    for aid, domain, sid, _, data_json in asset_rows:
        data = json.loads(data_json)
        eligible_assets[aid] = {"id": aid, "domain": domain, "subject_id": sid, "data": data}
        if sid:
            asset_subjects[aid] = sid
        scene_attrs = data.get("scene_attributes") or {}
        subj_attrs = (data.get("subject") or {}).get("scene_attributes") or {}
        asset_whens[aid] = _when_hierarchy({**subj_attrs, **scene_attrs}, vocab)

    # 1. palettePrior: 直接支持ゲート（subjects>=min_subjects & nEff>=min_n_eff）
    gated_palette_priors: list[dict[str, Any]] = []
    for row in summary["palettePrior"]:
        adopted_roles = {
            role: val
            for role, val in row["roles"].items()
            if val["subjects"] >= min_subjects and val["nEff"] >= min_n_eff
        }
        if adopted_roles:
            gated_palette_priors.append({"when": row["when"], "roles": adopted_roles})

    # 2. materialPrior: 実測材質のうち直接支持ゲート通過材質のみ採用し再正規化
    per_asset_role_mat_areas: dict[str, dict[str, dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(float))
    )
    for aid, data_json in region_rows:
        if aid not in eligible_assets or aid not in asset_subjects:
            continue
        rdata = json.loads(data_json)
        tattrs = rdata.get("terrain_attributes") or {}
        role = tattrs.get("role")
        material = tattrs.get("material")
        if role is None or material is None:
            src_cls = rdata.get("instance_id")
            if src_cls and src_cls in class_mapping:
                spec = class_mapping[src_cls]
                role = role or spec.get("role")
                material = material or spec.get("material")
        if role not in rank or not material or material not in allowed_materials:
            continue
        area = float(rdata.get("area_ratio") or 0.0)
        if area > 0.0 and math.isfinite(area):
            per_asset_role_mat_areas[aid][role][material] += area

    gated_material_priors, adopted_material_report = _compute_gated_material_priors(
        per_asset_role_mat_areas,
        asset_subjects,
        asset_whens,
        role_order,
        allowed_materials,
        min_subjects=min_subjects,
        min_n_eff=min_n_eff,
    )

    # 3. relationRule: 全体ゲート AND 有彩色ゲートを両方満たすペアのみ採用
    per_asset_role_colors: dict[str, dict[str, list[tuple[float, float, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for aid, full_role, data_json in group_rows:
        if aid not in eligible_assets or aid not in asset_subjects:
            continue
        domain_prefix, role = full_role.split("/", 1)
        if domain_prefix != "real_building" or role not in rank:
            continue
        gdata = json.loads(data_json)
        observations = gdata.get("observations") or []
        if not observations:
            continue
        dominant = observations[0]["observed_oklab"]["dominant"]
        if len(dominant) == 3 and all(math.isfinite(float(v)) for v in dominant):
            per_asset_role_colors[aid][role].append(
                (float(dominant[0]), float(dominant[1]), float(dominant[2]))
            )

    chromatic_support = _compute_chromatic_relation_support(
        per_asset_role_colors,
        asset_subjects,
        asset_whens,
        role_order,
    )
    gated_relation_rules: list[dict[str, Any]] = []
    for rule in summary["relationRule"]:
        overall_ok = rule["subjects"] >= min_subjects and rule["nEff"] >= min_n_eff
        ch = chromatic_support.get(
            (canonical(rule["when"]), (rule["pair"][0], rule["pair"][1])),
            {"subjects": 0, "nEff": 0.0},
        )
        chromatic_ok = ch["subjects"] >= min_subjects and ch["nEff"] >= min_n_eff
        if overall_ok and chromatic_ok:
            gated_relation_rules.append(rule)

    # 4. provenance
    licenses, attributions = _extract_attributions_and_licenses(
        eligible_assets, prov_by_asset, dataset_config
    )

    pack: dict[str, Any] = {
        "formatVersion": FORMAT_VERSION,
        "packVersion": pack_version,
        "taxonomyVersion": manifest["taxonomy_version"],
        "vocabularyVersion": vocab["vocabularyVersion"],
        "palettePrior": gated_palette_priors,
        "materialPrior": gated_material_priors,
        "relationRule": gated_relation_rules,
        "accentRule": [],
        "provenance": {
            "dataLicense": "MIT",
            "inputs": len(eligible_assets),
            "subjects": len(set(asset_subjects.values())),
            "licenses": licenses,
            "attributions": attributions,
            "snapshot": {
                "id": expected_hash,
                "sha256": expected_hash,
            },
            "generator": {
                "repository": repository,
                "commit": commit_sha,
            },
        },
    }

    pack_json = (
        json.dumps(pack, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )

    # 正本 parse_colorpack + 配布境界 + DB停止台帳照合（session接続時）
    validate_colorpack_json(
        pack_json,
        session=session,
        selection=manifest["selection"] if session is not None else None,
    )

    adopted_palette_roles = sorted(
        {role for row in gated_palette_priors if row["when"] == {} for role in row["roles"]}
    )
    adopted_material_roles = sorted(
        {role for row in gated_material_priors if row["when"] == {} for role in row["roles"]}
    )
    adopted_relation_pairs = sorted(
        f"{rule['pair'][0]}->{rule['pair'][1]}"
        for rule in gated_relation_rules
        if rule["when"] == {}
    )

    pack_support_report: dict[str, Any] = {
        "packVersion": pack_version,
        "taxonomyVersion": pack["taxonomyVersion"],
        "vocabularyVersion": pack["vocabularyVersion"],
        "snapshot_id": expected_hash,
        "generator": pack["provenance"]["generator"],
        "inputs": pack["provenance"]["inputs"],
        "subjects": pack["provenance"]["subjects"],
        "licenses": licenses,
        "attributions_count": len(attributions),
        "adopted": {
            "palette_roles": adopted_palette_roles,
            "material_roles": adopted_material_roles,
            "role_materials": adopted_material_report,
            "relation_pairs": adopted_relation_pairs,
            "accent_rules": 0,
        },
        "support_report": summary["support_report"],
    }

    return PackBuildResult(
        pack=pack,
        pack_json=pack_json,
        support_report=pack_support_report,
        manifest=manifest,
    )


def render_pack_support_report_markdown(report: Mapping[str, Any]) -> str:
    """配色パックv1の支持範囲レポート（採用状況・未達除外）を決定的なMarkdownへ整形する。"""
    sr = report["support_report"]
    adopted = report["adopted"]
    lines = [
        "# 配色パック v1 支持範囲レポート",
        "",
        f"- packVersion: `{report['packVersion']}`",
        f"- taxonomyVersion: `{report['taxonomyVersion']}`",
        f"- vocabularyVersion: `{report['vocabularyVersion']}`",
        f"- snapshot_id: `{report['snapshot_id']}`",
        f"- generator.commit: `{report['generator']['commit']}`",
        f"- 適格入力画像数 (`inputs`): {report['inputs']}",
        f"- 確定被写体数 (`subjects`): {report['subjects']}",
        f"- ライセンス内訳 (`licenses`): "
        f"`{json.dumps(report['licenses'], ensure_ascii=False, sort_keys=True)}`",
        f"- 帰属件数 (`attributions`): {report['attributions_count']}",
        f"- 採用 palettePrior 役割 (`when: {{}}`): "
        f"`{', '.join(adopted['palette_roles']) or '(なし)'}`",
        f"- 採用 materialPrior 役割 (`when: {{}}`): "
        f"`{', '.join(adopted['material_roles']) or '(なし)'}`",
        f"- 採用 relationRule ペア (`when: {{}}`): "
        f"`{', '.join(adopted['relation_pairs']) or '(なし)'}`",
        f"- 採用 accentRule 件数: {adopted['accent_rules']}",
        "",
        "## 公開役割別支持範囲（`when: {}`）",
        "",
        "| 役割 | n | subjects | nEff | 観測有無 | 採用 |",
        "| --- | ---: | ---: | ---: | :---: | :---: |",
    ]
    for role, metrics in sr["roles"].items():
        is_adopted = role in adopted["palette_roles"]
        lines.append(
            f"| `{role}` | {metrics['n']} | {metrics['subjects']} | "
            f"{metrics['nEff']:.6f} | {'あり' if metrics['supported'] else '未観測'} | "
            f"{'採用' if is_adopted else '未採用'} |"
        )

    lines.extend(
        [
            "",
            "## 実測材質別支持範囲と再正規化比率（`when: {}`）",
            "",
            "| 役割 : 材質 | 元比率 | 採用再正規化比率 | n | subjects | nEff | 採用 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | :---: |",
        ]
    )
    if sr["role_materials"]:
        for key, metrics in sorted(sr["role_materials"].items()):
            ad = adopted["role_materials"].get(key)
            ad_ratio = f"{ad['ratio']:.6f}" if ad else "-"
            lines.append(
                f"| `{key}` | {metrics['ratio']:.6f} | {ad_ratio} | {metrics['n']} | "
                f"{metrics['subjects']} | {metrics['nEff']:.6f} | "
                f"{'採用' if ad else '未採用'} |"
            )
    else:
        lines.append("| （実測材質なし） | - | - | 0 | 0 | 0.000000 | - |")

    lines.extend(
        [
            "",
            "## 公開役割共起ペア別支持範囲（`when: {}`）",
            "",
            "| ペア | n | subjects | nEff | 有彩色n | 有彩色subjects | 有彩色nEff | 採用 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
        ]
    )
    if sr["relations"]:
        for pair, metrics in sr["relations"].items():
            is_adopted = pair in adopted["relation_pairs"]
            lines.append(
                f"| `{pair}` | {metrics['n']} | {metrics['subjects']} | "
                f"{metrics['nEff']:.6f} | {metrics['chromatic_n']} | "
                f"{metrics['chromatic_subjects']} | {metrics['chromatic_nEff']:.6f} | "
                f"{'採用' if is_adopted else '未採用'} |"
            )
    else:
        lines.append("| （共起ペアなし） | 0 | 0 | 0.000000 | 0 | 0 | 0.000000 | - |")

    lines.append("")
    return "\n".join(lines)
