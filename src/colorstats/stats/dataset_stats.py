"""固定データセットsnapshotから公開役割集約・実測材質集計・ラジアン円周dh・支持範囲レポートを生成する。"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any

import duckdb

from colorstats.dataset.audit import load_dataset_sources_config
from colorstats.stats import distributions
from colorstats.stats.snapshot import canonical, verify

ACHROMATIC_CHROMA_THRESHOLD = 0.02
QUANTILE_PROBS = (0.05, 0.25, 0.50, 0.75, 0.95)
DEFAULT_VOCABULARY: dict[str, Any] = {
    "formatVersion": 1,
    "vocabularyVersion": "1.0.0",
    "roleParts": {
        "foundation": ["plinth", "stairs_entry"],
        "wall_main": ["wall_main", "gable_wall"],
        "wall_secondary": ["wall_secondary"],
        "frame": ["column", "beam", "half_timber"],
        "roof": ["roof_surface"],
        "trim": ["eave", "ridge", "gable_trim", "cornice", "band_course"],
        "window_frame": ["window_frame"],
        "floor": ["floor_visible"],
        "path": ["path", "path_natural"],
        "accent": ["accent_other"],
    },
    "materials": [
        "stone",
        "brick",
        "wood",
        "plaster",
        "terracotta",
        "concrete",
        "metal",
        "glass",
        "soil",
        "sand",
        "plant",
        "wool",
        "ice_snow",
        "ore",
        "mineral",
        "light",
        "liquid",
        "other",
    ],
    "styleMap": {"medieval": "medieval", "japanese": "japanese", "modern": "modern"},
    "buildingTypeMap": {"house": "house", "tower": "tower", "castle": "castle"},
    "biomeMap": {},
}


def wrap_radians(angle: float) -> float:
    """角度（ラジアン）を [-π, π) へ正規化する（+π は -π へ正規化）。"""
    if not math.isfinite(angle):
        raise ValueError("角度は有限値である必要があります")
    wrapped = ((angle + math.pi) % (2.0 * math.pi)) - math.pi
    if wrapped >= math.pi or math.isclose(wrapped, math.pi, rel_tol=0.0, abs_tol=1e-15):
        wrapped = -math.pi
    if wrapped < -math.pi:
        wrapped = -math.pi
    return float(wrapped)


def weighted_quantiles(values_and_weights: list[tuple[float, float]]) -> list[float]:
    """(値, 正の重み) 列から 5/25/50/75/95% の昇順分位点配列を返す。"""
    masses = distributions.empirical(values_and_weights)
    if not masses:
        return []
    qs = [float(item["value"]) for item in distributions.quantiles(masses)]
    # 数値誤差による微小な逆転を防止
    for i in range(1, len(qs)):
        if qs[i] < qs[i - 1]:
            qs[i] = qs[i - 1]
    return qs


def circular_dh_summary(
    deltas_and_weights: list[tuple[float, float]],
) -> dict[str, Any]:
    """有彩色観測の (Δh_rad, weight) 列から円周平均 origin ∈ [-π, π) と相対5分位点を算出する。"""
    if not deltas_and_weights:
        raise ValueError("円周平均を計算する有彩色観測がありません")
    sin_sum = math.fsum(w * math.sin(dh) for dh, w in deltas_and_weights)
    cos_sum = math.fsum(w * math.cos(dh) for dh, w in deltas_and_weights)
    if math.hypot(sin_sum, cos_sum) <= 1e-12:
        # 完全対称な退化ケースは最大重み（同値なら最小角）へ決定的に固定
        best = min(deltas_and_weights, key=lambda item: (-item[1], wrap_radians(item[0])))
        origin = wrap_radians(best[0])
    else:
        origin = wrap_radians(math.atan2(sin_sum, cos_sum))
    relative = [(wrap_radians(dh - origin), w) for dh, w in deltas_and_weights]
    qs = weighted_quantiles(relative)
    qs = [max(-math.pi, min(math.pi, q)) for q in qs]
    return {"origin": origin, "quantiles": qs}


def _when_hierarchy(
    attrs: dict[str, Any],
    vocabulary: dict[str, Any],
) -> list[dict[str, str]]:
    """4階層 when 条件列を返す。属性未付与標本は [{}] のみ。"""
    style_map = vocabulary.get("styleMap") or {}
    biome_map = vocabulary.get("biomeMap") or {}
    btype_map = vocabulary.get("buildingTypeMap") or {}

    raw_style = attrs.get("style")
    raw_biome = attrs.get("biomeLike") or attrs.get("biome_like")
    raw_btype = attrs.get("buildingType") or attrs.get("building_type")

    style = style_map.get(raw_style) if isinstance(raw_style, str) else None
    biome = (
        biome_map.get(raw_biome, raw_biome if raw_biome in set(biome_map.values()) else None)
        if isinstance(raw_biome, str)
        else None
    )
    btype = btype_map.get(raw_btype) if isinstance(raw_btype, str) else None

    result: list[dict[str, str]] = [{}]
    if style:
        result.append({"style": style})
        if biome:
            result.append({"style": style, "biomeLike": biome})
            if btype:
                result.append({"style": style, "biomeLike": biome, "buildingType": btype})
    return result


def _support_metrics(subject_counts: Counter[str]) -> dict[str, Any]:
    counts = list(subject_counts.values())
    n = sum(counts)
    subjects = len(counts)
    sq = sum(c * c for c in counts)
    n_eff = (n * n) / sq if sq > 0 else 0.0
    return {"n": n, "subjects": subjects, "nEff": round(n_eff, 6)}


def _subject_equal_weights(records: list[dict[str, Any]]) -> list[float]:
    by_subject = Counter(r["subject_id"] for r in records)
    return [1.0 / by_subject[r["subject_id"]] for r in records]


def compute_relation_rules(
    per_asset_role_colors: dict[str, dict[str, list[tuple[float, float, float]]]],
    asset_subjects: dict[str, str],
    asset_whens: dict[str, list[dict[str, str]]],
    role_order: list[str],
    *,
    achromatic_threshold: float = ACHROMATIC_CHROMA_THRESHOLD,
    min_subjects: int = 10,
    min_n_eff: float = 10.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """同一画像内で一意に確定した異なる公開roleペアの共起関係とラジアン円周dhを集計する。

    同一画像内で同じroleの観測が2件以上ある場合（一対多）はそのroleを含むペアを除外する。
    """
    rank = {role: idx for idx, role in enumerate(role_order)}
    pair_observations: dict[tuple[str, tuple[str, str]], list[dict[str, Any]]] = defaultdict(list)
    one_to_many_excluded: Counter[tuple[str, str]] = Counter()
    when_lookup: dict[str, dict[str, str]] = {}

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
                one_to_many_excluded[(first, second)] += 1
                continue
            la, aa, ba = obs_a[0]
            lb, ab, bb = obs_b[0]
            ca = math.hypot(aa, ba)
            cb = math.hypot(ab, bb)
            ha = math.atan2(ba, aa)
            hb = math.atan2(bb, ab)
            is_achromatic = min(ca, cb) <= achromatic_threshold
            obs = {
                "asset_id": aid,
                "subject_id": sid,
                "dL": float(lb - la),
                "dC": float(cb - ca),
                "dh": None if is_achromatic else wrap_radians(hb - ha),
                "achromatic": is_achromatic,
            }
            for w in whens:
                w_key = canonical(w)
                when_lookup[w_key] = w
                pair_observations[(w_key, (first, second))].append(obs)

    relation_rules: list[dict[str, Any]] = []
    pair_report: dict[str, Any] = {}

    for (w_key, pair), obs_list in sorted(
        pair_observations.items(),
        key=lambda item: (item[0][0], rank[item[0][1][0]], rank[item[0][1][1]]),
    ):
        obs_list.sort(key=lambda o: o["asset_id"])
        subj_counts = Counter(o["subject_id"] for o in obs_list)
        support = _support_metrics(subj_counts)
        weights = _subject_equal_weights(obs_list)

        dl_q = weighted_quantiles([(o["dL"], w) for o, w in zip(obs_list, weights, strict=True)])
        dc_q = weighted_quantiles([(o["dC"], w) for o, w in zip(obs_list, weights, strict=True)])

        chromatic = [o for o in obs_list if not o["achromatic"] and o["dh"] is not None]
        achromatic_count = len(obs_list) - len(chromatic)
        chromatic_support = _support_metrics(Counter(o["subject_id"] for o in chromatic))
        dh_summary: dict[str, Any] | None = None
        if chromatic:
            ch_weights = _subject_equal_weights(chromatic)
            dh_summary = circular_dh_summary(
                [(o["dh"], w) for o, w in zip(chromatic, ch_weights, strict=True)]
            )

        pair_key = f"{pair[0]}->{pair[1]}"
        if w_key == canonical({}):
            pair_report[pair_key] = {
                **support,
                "chromatic_n": chromatic_support["n"],
                "chromatic_subjects": chromatic_support["subjects"],
                "chromatic_nEff": chromatic_support["nEff"],
                "chromatic_gate_passed": chromatic_support["subjects"] >= min_subjects
                and chromatic_support["nEff"] >= min_n_eff,
                "achromatic_excluded": achromatic_count,
                "one_to_many_excluded": one_to_many_excluded.get(pair, 0),
                "gate_passed": support["subjects"] >= min_subjects
                and support["nEff"] >= min_n_eff,
                "has_dh": dh_summary is not None,
            }

        if dh_summary is not None:
            relation_rules.append(
                {
                    "when": when_lookup[w_key],
                    "pair": [pair[0], pair[1]],
                    "dL": dl_q,
                    "dC": dc_q,
                    "dh": dh_summary,
                    "n": support["n"],
                    "subjects": support["subjects"],
                    "nEff": support["nEff"],
                    "support": {"status": "direct"},
                }
            )

    for pair, count in sorted(
        one_to_many_excluded.items(), key=lambda item: (rank[item[0][0]], rank[item[0][1]])
    ):
        pair_key = f"{pair[0]}->{pair[1]}"
        if pair_key not in pair_report:
            pair_report[pair_key] = {
                "n": 0,
                "subjects": 0,
                "nEff": 0.0,
                "chromatic_n": 0,
                "chromatic_subjects": 0,
                "chromatic_nEff": 0.0,
                "chromatic_gate_passed": False,
                "achromatic_excluded": 0,
                "one_to_many_excluded": count,
                "gate_passed": False,
                "has_dh": False,
            }

    return relation_rules, pair_report


def compute_material_priors(
    per_asset_role_material_areas: dict[str, dict[str, dict[str, float]]],
    asset_subjects: dict[str, str],
    asset_whens: dict[str, list[dict[str, str]]],
    role_order: list[str],
    allowed_materials: set[str],
    *,
    min_subjects: int = 10,
    min_n_eff: float = 10.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """実測材質ラベル付き領域から、確定Subject単位で正規化した材質確率分布を算出する。

    材質ラベルがない部位や未観測役割に材質確率・分布を人工補造しない。
    """
    rank = {role: idx for idx, role in enumerate(role_order)}
    # (when_key, role) -> subject_id -> list[dict[material, ratio]]
    grouped: dict[tuple[str, str], dict[str, list[dict[str, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    pair_subject_counts: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    when_lookup: dict[str, dict[str, str]] = {}

    for aid in sorted(per_asset_role_material_areas):
        sid = asset_subjects.get(aid)
        if not sid:
            continue
        whens = asset_whens.get(aid) or [{}]
        for role, mat_areas in sorted(per_asset_role_material_areas[aid].items()):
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
                if w_key == canonical({}):
                    for m in ratios:
                        pair_subject_counts[(role, m)][sid] += 1

    by_when_roles: dict[str, dict[str, dict[str, float]]] = defaultdict(dict)
    role_material_report: dict[str, Any] = {}

    for (w_key, role), subj_dict in sorted(
        grouped.items(), key=lambda item: (item[0][0], rank[item[0][1]])
    ):
        subject_means: dict[str, list[float]] = defaultdict(list)
        all_mats = sorted({m for rows in subj_dict.values() for row in rows for m in row})
        num_subjects = len(subj_dict)
        for sid in sorted(subj_dict):
            img_rows = subj_dict[sid]
            for m in all_mats:
                subj_val = math.fsum(row.get(m, 0.0) for row in img_rows) / len(img_rows)
                subject_means[m].append(subj_val)
        raw_probs = {
            m: math.fsum(subject_means[m]) / num_subjects
            for m in all_mats
        }
        norm_total = math.fsum(raw_probs.values())
        if norm_total <= 0.0:
            continue
        probs = {
            m: round(val / norm_total, 8)
            for m, val in sorted(raw_probs.items())
            if val > 0.0
        }
        # 丸め誤差で合計が1からずれる場合は最大要素で厳密に1.0へ合わせる
        diff = 1.0 - math.fsum(probs.values())
        if probs and abs(diff) > 0.0:
            top_mat = max(probs, key=lambda k: (probs[k], k))
            probs[top_mat] = round(probs[top_mat] + diff, 8)
        by_when_roles[w_key][role] = probs

        if w_key == canonical({}):
            for m, prob in probs.items():
                metrics = _support_metrics(pair_subject_counts[(role, m)])
                role_material_report[f"{role}:{m}"] = {
                    **metrics,
                    "ratio": prob,
                    "gate_passed": metrics["subjects"] >= min_subjects
                    and metrics["nEff"] >= min_n_eff,
                }

    material_priors = [
        {"when": when_lookup[w_key], "roles": roles}
        for w_key, roles in sorted(by_when_roles.items())
        if roles
    ]
    return material_priors, role_material_report


def summarize_dataset_snapshot(
    snapshot_dir: Path,
    expected_hash: str,
    *,
    dataset_config: dict[str, Any] | None = None,
    vocabulary: dict[str, Any] | None = None,
    min_subjects: int = 10,
    min_n_eff: float = 10.0,
) -> dict[str, Any]:
    """検証済み固定snapshotから公開役割集約・実測材質・円周dh・支持範囲レポートを生成する。"""
    manifest = verify(snapshot_dir, expected_hash)
    vocab = vocabulary or DEFAULT_VOCABULARY
    role_order = list(vocab["roleParts"].keys())
    allowed_materials = set(vocab["materials"])
    rank = {role: idx for idx, role in enumerate(role_order)}
    class_mapping = (dataset_config or {}).get("class_mapping") or {}

    with duckdb.connect(config={"threads": 1}) as db:
        for table in ("assets", "provenance", "regions", "groups"):
            db.read_parquet(str(Path(snapshot_dir) / f"{table}.parquet")).create_view(table)

        asset_rows = db.execute(
            "SELECT id, domain, subject_id, eligible, reasons, data FROM assets ORDER BY id"
        ).fetchall()
        prov_rows = db.execute(
            "SELECT asset_id, source_id, data FROM provenance ORDER BY asset_id"
        ).fetchall()
        group_rows = db.execute(
            "SELECT id, asset_id, role, eligible, data FROM groups "
            "WHERE eligible ORDER BY asset_id, role"
        ).fetchall()
        region_rows = db.execute(
            "SELECT id, asset_id, label, data FROM regions ORDER BY asset_id, id"
        ).fetchall()

    eligible_assets: dict[str, dict[str, Any]] = {}
    asset_subjects: dict[str, str] = {}
    asset_whens: dict[str, list[dict[str, str]]] = {}
    license_counts: Counter[str] = Counter()
    snapshot_exclusions: Counter[str] = Counter()

    prov_by_asset = {aid: json.loads(data) for aid, _, data in prov_rows}

    for aid, domain, sid, eligible, reasons_json, data_json in asset_rows:
        reasons = json.loads(reasons_json)
        if not eligible:
            for r in reasons:
                snapshot_exclusions[r] += 1
            continue
        data = json.loads(data_json)
        eligible_assets[aid] = {"id": aid, "domain": domain, "subject_id": sid, "data": data}
        if sid:
            asset_subjects[aid] = sid
        scene_attrs = data.get("scene_attributes") or {}
        subj_attrs = (data.get("subject") or {}).get("scene_attributes") or {}
        asset_whens[aid] = _when_hierarchy({**subj_attrs, **scene_attrs}, vocab)
        lic = (data.get("d15_license") or {}).get("source") or (
            prov_by_asset.get(aid) or {}
        ).get("license")
        if lic:
            license_counts[str(lic)] += 1

    # C3: groups テーブル（画像×公開role和集合）から1回だけ色抽出
    per_asset_role_colors: dict[str, dict[str, list[tuple[float, float, float]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    palette_obs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    when_lookup: dict[str, dict[str, str]] = {canonical({}): {}}
    seen_asset_role: set[tuple[str, str]] = set()

    for _, aid, full_role, _, data_json in group_rows:
        if aid not in eligible_assets or aid not in asset_subjects:
            continue
        domain_prefix, role = full_role.split("/", 1)
        if domain_prefix != "real_building" or role not in rank:
            continue
        if (aid, role) in seen_asset_role:
            raise ValueError(f"同一画像内で公開roleが重複しています: {aid}/{role}")
        seen_asset_role.add((aid, role))
        gdata = json.loads(data_json)
        observations = gdata.get("observations") or []
        if not observations:
            continue
        dominant = observations[0]["observed_oklab"]["dominant"]
        if len(dominant) != 3 or not all(math.isfinite(float(v)) for v in dominant):
            continue
        color_tuple = (float(dominant[0]), float(dominant[1]), float(dominant[2]))
        per_asset_role_colors[aid][role].append(color_tuple)
        rec = {
            "asset_id": aid,
            "subject_id": asset_subjects[aid],
            "L": color_tuple[0],
            "a": color_tuple[1],
            "b": color_tuple[2],
            "area_ratio": float(gdata.get("area_ratio") or 0.0),
        }
        for w in asset_whens[aid]:
            w_key = canonical(w)
            when_lookup[w_key] = w
            palette_obs[(w_key, role)].append(rec)

    by_when_palette: dict[str, dict[str, Any]] = defaultdict(dict)
    role_support_report: dict[str, Any] = {}

    for (w_key, role), obs_list in sorted(
        palette_obs.items(), key=lambda item: (item[0][0], rank[item[0][1]])
    ):
        obs_list.sort(key=lambda o: o["asset_id"])
        subj_counts = Counter(o["subject_id"] for o in obs_list)
        support = _support_metrics(subj_counts)
        weights = _subject_equal_weights(obs_list)
        oklab = {
            axis: weighted_quantiles([(o[axis], w) for o, w in zip(obs_list, weights, strict=True)])
            for axis in ("L", "a", "b")
        }
        by_when_palette[w_key][role] = {
            "oklab": oklab,
            "n": support["n"],
            "subjects": support["subjects"],
            "nEff": support["nEff"],
            "support": {"status": "direct"},
        }
        if w_key == canonical({}):
            role_support_report[role] = {
                **support,
                "supported": True,
                "gate_passed": support["subjects"] >= min_subjects
                and support["nEff"] >= min_n_eff,
            }

    for role in role_order:
        if role not in role_support_report:
            role_support_report[role] = {
                "n": 0,
                "subjects": 0,
                "nEff": 0.0,
                "supported": False,
                "gate_passed": False,
            }

    palette_priors = [
        {"when": when_lookup[w_key], "roles": roles}
        for w_key, roles in sorted(by_when_palette.items())
        if roles
    ]

    # 実測材質集計（regionsテーブルから材質ラベル付き領域のみを抽出）
    per_asset_role_mat_areas: dict[str, dict[str, dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(float))
    )
    for _, aid, _, data_json in region_rows:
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

    material_priors, role_material_report = compute_material_priors(
        per_asset_role_mat_areas,
        asset_subjects,
        asset_whens,
        role_order,
        allowed_materials,
        min_subjects=min_subjects,
        min_n_eff=min_n_eff,
    )

    relation_rules, pair_report = compute_relation_rules(
        per_asset_role_colors,
        asset_subjects,
        asset_whens,
        role_order,
        min_subjects=min_subjects,
        min_n_eff=min_n_eff,
    )

    # 入力由来メタデータ（最終配布物の dataLicense: "MIT"・DATA_LICENSE 整形は pack 生成側の責務）
    ds_prov = (dataset_config or {}).get("provenance") or {}
    annotation_attributions = list(ds_prov.get("attributions") or [])
    individual_attributions_count = 0
    cc_by_attributed_count = 0
    for aid in sorted(eligible_assets):
        prov_row = prov_by_asset.get(aid) or {}
        has_url = bool((prov_row.get("url") or "").strip())
        has_author = bool((prov_row.get("author") or "").strip())
        lic = str(prov_row.get("license") or "")
        if has_url and (has_author or lic in {"cc0", "pd", "pdm"}):
            individual_attributions_count += 1
        if lic.startswith("cc-by-") and has_author and has_url:
            cc_by_attributed_count += 1

    provenance = {
        "annotation_license": ds_prov.get("dataLicense") or "cc-by-4.0",
        "inputs": len(eligible_assets),
        "subjects": len(set(asset_subjects.values())),
        "source_licenses": dict(sorted(license_counts.items())),
        "annotation_attributions": annotation_attributions,
        "individual_attributions_in_snapshot": individual_attributions_count,
        "cc_by_attributed_in_snapshot": cc_by_attributed_count,
        "snapshot": {
            "id": expected_hash,
            "sha256": expected_hash,
        },
    }

    return {
        "formatVersion": 1,
        "taxonomyVersion": manifest["taxonomy_version"],
        "vocabularyVersion": vocab["vocabularyVersion"],
        "snapshot_id": expected_hash,
        "palettePrior": palette_priors,
        "materialPrior": material_priors,
        "relationRule": relation_rules,
        "accentRule": [],
        "provenance": provenance,
        "support_report": {
            "thresholds": {"min_subjects": min_subjects, "min_n_eff": min_n_eff},
            "roles": role_support_report,
            "role_materials": role_material_report,
            "relations": pair_report,
            "snapshot_counts": manifest["counts"],
            "snapshot_exclusions": dict(sorted(snapshot_exclusions.items())),
        },
    }


def render_support_report_markdown(report: dict[str, Any]) -> str:
    """支持範囲レポート JSON から決定的な日本語 Markdown レポートを生成する。"""
    sr = report["support_report"]
    prov = report["provenance"]
    lines = [
        "# 既存データセット色統計・支持範囲レポート",
        "",
        f"- snapshot_id: `{report['snapshot_id']}`",
        f"- taxonomyVersion: `{report['taxonomyVersion']}`",
        f"- vocabularyVersion: `{report['vocabularyVersion']}`",
        f"- 適格入力画像数 (`inputs`): {prov['inputs']}",
        f"- 確定被写体数 (`subjects`): {prov['subjects']}",
        f"- 入力画像ライセンス内訳 (`source_licenses`): "
        f"`{json.dumps(prov['source_licenses'], ensure_ascii=False, sort_keys=True)}`",
        f"- アノテーションライセンス (`annotation_license`): `{prov['annotation_license']}`",
        f"- snapshot 内個別帰属記録件数: {prov['individual_attributions_in_snapshot']}"
        f"（うち CC BY 帰属確認済み: {prov['cc_by_attributed_in_snapshot']}）",
        "",
        "## 公開役割別支持範囲（`when: {}`）",
        "",
        "| 役割 | n | subjects | nEff | 観測有無 | ゲート通過 |",
        "| --- | ---: | ---: | ---: | :---: | :---: |",
    ]
    for role, metrics in sr["roles"].items():
        lines.append(
            f"| `{role}` | {metrics['n']} | {metrics['subjects']} | "
            f"{metrics['nEff']:.6f} | {'あり' if metrics['supported'] else '未観測'} | "
            f"{'通過' if metrics['gate_passed'] else '未達'} |"
        )
    lines.extend(
        [
            "",
            "## 実測材質別支持範囲（`when: {}`）",
            "",
            "| 役割 : 材質 | 比率 | n | subjects | nEff | ゲート通過 |",
            "| --- | ---: | ---: | ---: | ---: | :---: |",
        ]
    )
    if sr["role_materials"]:
        for key, metrics in sorted(sr["role_materials"].items()):
            lines.append(
                f"| `{key}` | {metrics['ratio']:.6f} | {metrics['n']} | "
                f"{metrics['subjects']} | {metrics['nEff']:.6f} | "
                f"{'通過' if metrics['gate_passed'] else '未達'} |"
            )
    else:
        lines.append("| （実測材質なし） | - | 0 | 0 | 0.000000 | - |")

    lines.extend(
        [
            "",
            "## 公開役割共起ペア別支持範囲（`when: {}`）",
            "",
            "| ペア | n | subjects | nEff | 全体ゲート | 有彩色n | 有彩色subjects "
            "| 有彩色nEff | 有彩色ゲート | 無彩色除外 | 一対多除外 |",
            "| --- | ---: | ---: | ---: | :---: | ---: | ---: | ---: | :---: | ---: | ---: |",
        ]
    )
    if sr["relations"]:
        for pair, metrics in sr["relations"].items():
            lines.append(
                f"| `{pair}` | {metrics['n']} | {metrics['subjects']} | "
                f"{metrics['nEff']:.6f} | {'通過' if metrics['gate_passed'] else '未達'} | "
                f"{metrics['chromatic_n']} | {metrics['chromatic_subjects']} | "
                f"{metrics['chromatic_nEff']:.6f} | "
                f"{'通過' if metrics['chromatic_gate_passed'] else '未達'} | "
                f"{metrics['achromatic_excluded']} | {metrics['one_to_many_excluded']} |"
            )
    else:
        lines.append("| （共起ペアなし） | 0 | 0 | 0.000000 | - | 0 | 0 | 0.000000 | - | 0 | 0 |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="固定データセットsnapshotから公開役割色統計と支持範囲レポートを生成する"
    )
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--config", type=Path, default=Path("configs/dataset_sources.yaml"))
    parser.add_argument("--vocabulary", type=Path)
    parser.add_argument("--json-out", type=Path, required=True)
    parser.add_argument("--md-out", type=Path)
    parser.add_argument("--min-subjects", type=int, default=10)
    parser.add_argument("--min-n-eff", type=float, default=10.0)
    args = parser.parse_args(argv)

    cfg = load_dataset_sources_config(args.config)
    ds_cfg = cfg["datasets"]["coco_stuff_164k"]
    vocab = (
        json.loads(args.vocabulary.read_text(encoding="utf-8"))
        if args.vocabulary
        else DEFAULT_VOCABULARY
    )
    report = summarize_dataset_snapshot(
        args.snapshot,
        args.snapshot_id,
        dataset_config=ds_cfg,
        vocabulary=vocab,
        min_subjects=args.min_subjects,
        min_n_eff=args.min_n_eff,
    )
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if args.md_out:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(render_support_report_markdown(report), encoding="utf-8")
    print(
        json.dumps(
            {
                "snapshot_id": report["snapshot_id"],
                "inputs": report["provenance"]["inputs"],
                "subjects": report["provenance"]["subjects"],
                "palette_roles": sorted(
                    report["palettePrior"][0]["roles"].keys() if report["palettePrior"] else []
                ),
                "material_roles": sorted(
                    report["materialPrior"][0]["roles"].keys() if report["materialPrior"] else []
                ),
                "relation_rules": len(report["relationRule"]),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
