"""Issue #181 段階別集計・3系統アブレーション・§5.4推移的選出・§4.2機械判定。"""

from collections import Counter, defaultdict

import numpy as np
from bench.issue181.spec import (
    BOOT_ITERATIONS,
    BOOT_SEED,
    CANDIDATE_ORDER,
    DISABLED_ROLES_BY_POLICY,
    EVAL_ROLES,
    EXIST_ROLES,
    POLICY_CONFIGS,
    POLICY_ORDER,
    ROCK_NEGATIVE_STRATA,
    STRATA_SORTED,
)
from bench.issue182.sampling import assert_no_identifiers

from colorstats.analyze import region_policy

_CANDIDATE_RANK = {c: i for i, c in enumerate(CANDIDATE_ORDER)}
_POLICY_RANK = {p: i for i, p in enumerate(POLICY_ORDER)}


def _safe_div(num: int, den: int):
    return (num / den) if den > 0 else None


def evaluate_point_mask(truth_points, mask_values, target_role: str) -> dict:
    """単一対象role（tree/rock_face/rock_scree）の点評価と3感度系列を算出する。"""
    n_pos = n_neg = n_amb = 0
    hit = fp = det_amb = 0
    fp_by_stratum = Counter()
    hit_images = set()

    for pt in truth_points:
        key = (int(pt["image_number"]), int(pt["point_index"]))
        pred = bool(mask_values.get(key, False))
        lbl = pt["label"]
        if lbl == target_role:
            n_pos += 1
            if pred:
                hit += 1
                hit_images.add(int(pt["image_number"]))
        elif lbl == "ambiguous":
            n_amb += 1
            if pred:
                det_amb += 1
        else:
            n_neg += 1
            if pred:
                fp += 1
                fp_by_stratum[pt["stratum"]] += 1

    miss = n_pos - hit
    det_total = hit + fp + det_amb
    det_non_amb = hit + fp
    amb_miss = n_amb - det_amb

    return {
        "counts": {
            "n_pos": n_pos,
            "n_neg": n_neg,
            "n_amb": n_amb,
            "hit": hit,
            "miss": miss,
            "fp": fp,
            "det_amb": det_amb,
            "det_total": det_total,
            "hit_images": len(hit_images),
            "fp_by_stratum": {s: fp_by_stratum.get(s, 0) for s in STRATA_SORTED},
        },
        "series": {
            "primary_conservative": {
                "recall": _safe_div(hit, n_pos),
                "miss_rate": _safe_div(miss, n_pos),
                "fpr": _safe_div(fp, n_neg),
                "precision": _safe_div(hit, det_total),
            },
            "amb_excluded": {
                "recall": _safe_div(hit, n_pos),
                "miss_rate": _safe_div(miss, n_pos),
                "fpr": _safe_div(fp, n_neg),
                "precision": _safe_div(hit, det_non_amb),
            },
            "amb_as_fn_and_fp": {
                "recall": _safe_div(hit, n_pos + amb_miss),
                "miss_rate": _safe_div(miss + amb_miss, n_pos + amb_miss),
                "fpr": _safe_div(fp + det_amb, n_neg + det_amb),
                "precision": _safe_div(hit, det_total),
            },
        },
    }


def semantic_confusion_and_diagnostics(truth_points, semantic_values) -> dict:
    """7点ラベル×OneFormer 150クラスの1,200点混同行列と主要診断率を算出する。"""
    matrix = defaultdict(Counter)
    tree_total = tree_4_72 = tree_16_68 = 0
    rf_total = rf_34 = rf_16_68 = 0

    for pt in truth_points:
        key = (int(pt["image_number"]), int(pt["point_index"]))
        cls_id = int(semantic_values[key])
        lbl = pt["label"]
        matrix[lbl][str(cls_id)] += 1
        if lbl == "tree":
            tree_total += 1
            if cls_id in (4, 72):
                tree_4_72 += 1
            elif cls_id in (16, 68):
                tree_16_68 += 1
        elif lbl == "rock_face":
            rf_total += 1
            if cls_id == 34:
                rf_34 += 1
            elif cls_id in (16, 68):
                rf_16_68 += 1

    return {
        "confusion_matrix": {lbl: dict(sorted(cnt.items())) for lbl, cnt in sorted(matrix.items())},
        "semantic_tree_recall": _safe_div(tree_4_72, tree_total),
        "semantic_tree_on_mountain_hill_rate": _safe_div(tree_16_68, tree_total),
        "semantic_rock_face_on_34_rate": _safe_div(rf_34, rf_total),
        "semantic_rock_face_on_16_68_rate": _safe_div(rf_16_68, rf_total),
    }


def stage_drop_points(truth_points, raw_values, effective_values, exclusion_values, target_role):
    """正例点がraw未検出・除外理由・最終effectiveのどこへ分岐したかを点単位集計する。"""
    counts = {
        "total_pos": 0,
        "raw_miss": 0,
        "semantic_mismatch": 0,
        "coarse_support": 0,
        "conflict": 0,
        "sky": 0,
        "person": 0,
        "effective_hit": 0,
    }
    for pt in truth_points:
        if pt["label"] != target_role:
            continue
        counts["total_pos"] += 1
        key = (int(pt["image_number"]), int(pt["point_index"]))
        if effective_values.get(key, False):
            counts["effective_hit"] += 1
        elif not raw_values.get(key, False):
            counts["raw_miss"] += 1
        else:
            reason = exclusion_values.get(key)
            if reason in counts:
                counts[reason] += 1
            else:
                counts["semantic_mismatch"] += 1
    return counts


def image_cluster_tree_diagnostics(
    truth_points,
    baseline_mask_values,
    target_mask_values,
    *,
    seed: int = BOOT_SEED,
    iterations: int = BOOT_ITERATIONS,
) -> dict:
    """計画§4.1.3の画像単位tree被覆率差分布と層別クラスターブートストラップ95% CIを算出。"""
    per_image = {}
    by_stratum = defaultdict(list)

    for pt in truth_points:
        img = int(pt["image_number"])
        if img not in per_image:
            per_image[img] = {"stratum": pt["stratum"], "pos": 0, "base_hit": 0, "tgt_hit": 0}
            by_stratum[pt["stratum"]].append(img)
        if pt["label"] == "tree":
            key = (img, int(pt["point_index"]))
            per_image[img]["pos"] += 1
            if baseline_mask_values.get(key, False):
                per_image[img]["base_hit"] += 1
            if target_mask_values.get(key, False):
                per_image[img]["tgt_hit"] += 1

    deltas = []
    improved = unchanged = worsened = 0
    for rec in per_image.values():
        if rec["pos"] == 0:
            continue
        delta = (rec["tgt_hit"] - rec["base_hit"]) / rec["pos"]
        deltas.append(delta)
        if rec["tgt_hit"] > rec["base_hit"]:
            improved += 1
        elif rec["tgt_hit"] < rec["base_hit"]:
            worsened += 1
        else:
            unchanged += 1

    if deltas:
        arr = np.asarray(deltas, dtype=np.float64)
        q25, med, q75 = np.percentile(arr, [25.0, 50.0, 75.0]).tolist()
        iqr = q75 - q25
    else:
        med = iqr = None

    # 層別クラスターブートストラップ（画像をリサンプリング単位）
    rng = np.random.default_rng(seed)
    strata_arrays = []
    for stratum in sorted(by_stratum):
        imgs = sorted(by_stratum[stratum])
        pos_arr = np.array([per_image[i]["pos"] for i in imgs], dtype=np.int64)
        diff_arr = np.array(
            [per_image[i]["tgt_hit"] - per_image[i]["base_hit"] for i in imgs],
            dtype=np.int64,
        )
        strata_arrays.append((pos_arr, diff_arr))

    total_pos_boot = np.zeros(iterations, dtype=np.int64)
    total_diff_boot = np.zeros(iterations, dtype=np.int64)
    for pos_arr, diff_arr in strata_arrays:
        n = len(pos_arr)
        if n == 0:
            continue
        idx = rng.integers(0, n, size=(iterations, n))
        total_pos_boot += pos_arr[idx].sum(axis=1)
        total_diff_boot += diff_arr[idx].sum(axis=1)

    valid = total_pos_boot > 0
    if np.any(valid):
        boot_deltas = total_diff_boot[valid] / total_pos_boot[valid]
        ci_low, ci_high = np.percentile(boot_deltas, [2.5, 97.5]).tolist()
    else:
        ci_low = ci_high = None

    return {
        "images_with_tree": len(deltas),
        "improved_images": improved,
        "unchanged_images": unchanged,
        "worsened_images": worsened,
        "median_delta": med,
        "iqr_delta": iqr,
        "bootstrap_seed": seed,
        "bootstrap_iterations": iterations,
        "bootstrap_ci_95": [ci_low, ci_high],
    }


def _sample_mask_at_points(points_for_image, mask):
    result = {}
    for pt in points_for_image:
        key = (int(pt["image_number"]), int(pt["point_index"]))
        result[key] = bool(mask[int(pt["y"]), int(pt["x"])])
    return result


def evaluate_configuration_on_images(
    images_data,
    truth_points,
    version: str,
    *,
    labels,
) -> dict:
    """指定versionのconstrainを全画像へCPU適用し、点評価・画素診断を返す。"""
    pts_by_img = defaultdict(list)
    for pt in truth_points:
        pts_by_img[int(pt["image_number"])].append(pt)

    eff_values = {"tree": {}, "rock_face": {}, "rock_scree": {}}
    raw_values = {"tree": {}, "rock_face": {}, "rock_scree": {}}
    excl_values = {}
    pixel_totals = Counter()
    rock_on_mtn_hill = 0
    sky_overlap = person_overlap = multi_role = 0
    partition_ok = True

    for img_num in sorted(images_data):
        item = images_data[img_num]
        semantic = item["semantic"]
        rows = item["rows"]
        masks, reasons, metrics = region_policy.constrain(semantic, rows, labels, version=version)

        pixel_totals["raw_pixels"] += metrics["raw_pixels"]
        pixel_totals["effective_pixels"] += metrics["effective_pixels"]
        pixel_totals["void_pixels"] += metrics["void_pixels"]
        for k, v in metrics["excluded_pixels"].items():
            pixel_totals[f"excluded_{k}"] += v
        if "legacy_conflict_retained_pixels" in metrics:
            pixel_totals["legacy_conflict_retained_pixels"] += metrics[
                "legacy_conflict_retained_pixels"
            ]

        if metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) != (
            metrics["raw_pixels"]
        ):
            partition_ok = False

        count = np.zeros(semantic.shape, dtype=np.uint16)
        for m in masks.values():
            count += m
        multi_role += int((count > 1).sum())
        sky_overlap += int(((count > 0) & (semantic == 2)).sum())
        person_overlap += int(((count > 0) & (semantic == 12)).sum())

        mtn_hill = np.isin(semantic, [16, 68])
        for role_name in ("real_terrain/rock_face", "real_terrain/rock_scree"):
            if role_name in masks:
                rock_on_mtn_hill += int((masks[role_name] & mtn_hill).sum())

        img_pts = pts_by_img.get(img_num, ())
        for short, full in (
            ("tree", "real_terrain/tree"),
            ("rock_face", "real_terrain/rock_face"),
            ("rock_scree", "real_terrain/rock_scree"),
        ):
            mask = masks.get(full, np.zeros(semantic.shape, dtype=bool))
            eff_values[short].update(_sample_mask_at_points(img_pts, mask))

        raw_tree = np.zeros(semantic.shape, dtype=bool)
        raw_rf = np.zeros(semantic.shape, dtype=bool)
        raw_rs = np.zeros(semantic.shape, dtype=bool)
        for lbl, m, _ in rows:
            if lbl in ("vegetation_tree_canopy", "tree_trunk"):
                raw_tree |= m
            elif lbl == "rock_face":
                raw_rf |= m
            elif lbl == "rock_scree":
                raw_rs |= m
        raw_values["tree"].update(_sample_mask_at_points(img_pts, raw_tree))
        raw_values["rock_face"].update(_sample_mask_at_points(img_pts, raw_rf))
        raw_values["rock_scree"].update(_sample_mask_at_points(img_pts, raw_rs))

        for pt in img_pts:
            key = (img_num, int(pt["point_index"]))
            y, x = int(pt["y"]), int(pt["x"])
            for rname in ("sky", "person", "conflict", "coarse_support", "semantic_mismatch"):
                if rname in reasons and reasons[rname][y, x]:
                    excl_values[key] = rname
                    break

    return {
        "point_metrics": {
            role: evaluate_point_mask(truth_points, eff_values[role], role)
            for role in ("tree", "rock_face", "rock_scree")
        },
        "raw_point_metrics": {
            role: evaluate_point_mask(truth_points, raw_values[role], role)
            for role in ("tree", "rock_face", "rock_scree")
        },
        "drop_points": {
            role: stage_drop_points(
                truth_points, raw_values[role], eff_values[role], excl_values, role
            )
            for role in ("tree", "rock_face", "rock_scree")
        },
        "eff_values": eff_values,
        "pixel_totals": dict(pixel_totals),
        "safety": {
            "rock_pixels_on_mountain_or_hill": rock_on_mtn_hill,
            "sky_overlap_pixels": sky_overlap,
            "person_overlap_pixels": person_overlap,
            "multi_role_pixels": multi_role,
            "partition_exact": partition_ok,
        },
    }


def _tree_safe(entry, s0) -> bool:
    tc = entry["tree"]["counts"]
    tc0 = s0["tree"]["counts"]
    n_neg = tc0["n_neg"]
    return n_neg > 0 and (tc["fp"] - tc0["fp"]) * 1000 <= 10 * n_neg


def _t_eligible(entry, s0) -> bool:
    if not _tree_safe(entry, s0):
        return False
    tc = entry["tree"]["counts"]
    tc0 = s0["tree"]["counts"]
    n_pos = tc0["n_pos"]
    cond1 = (tc["hit"] - tc0["hit"]) * 1000 >= 80 * n_pos
    cond2 = tc0["miss"] > 0 and (tc0["miss"] - tc["miss"]) * 1000 >= 150 * tc0["miss"]
    return cond1 or cond2


def _r_eligible(policy_id: str, entry) -> bool:
    if policy_id not in ("P_rock_face", "P_rock_both", "P_full_face", "P_full_both"):
        return False
    rc = entry["rock_face"]["counts"]
    if any(rc["fp_by_stratum"].get(s, 0) != 0 for s in ROCK_NEGATIVE_STRATA):
        return False
    if rc["det_total"] <= 0 or rc["hit"] * 1000 < 750 * rc["det_total"]:
        return False
    return rc["hit"] >= 6 and rc["hit_images"] >= 4


def _scree_viable(entry_rock_both) -> bool:
    sc = entry_rock_both["rock_scree"]["counts"]
    if any(sc["fp_by_stratum"].get(s, 0) != 0 for s in ROCK_NEGATIVE_STRATA):
        return False
    if sc["det_total"] <= 0 or sc["hit"] * 1000 < 750 * sc["det_total"]:
        return False
    return sc["hit"] >= 8


def _score(entry, s0) -> int:
    tc = entry["tree"]["counts"]
    tc0 = s0["tree"]["counts"]
    rc = entry["rock_face"]["counts"]
    delta_h_tree = tc["hit"] - tc0["hit"]
    delta_fp_tree_pos = max(0, tc["fp"] - tc0["fp"])
    return delta_h_tree + rc["hit"] - 5 * (delta_fp_tree_pos + rc["fp"])


def select_best_configuration(matrix_24: dict) -> dict:
    """計画§5.4の推移的3段階選出アルゴリズムを実行する。

    matrix_24[(candidate_id, policy_id)] は {"tree": ..., "rock_face": ..., "rock_scree": ...}
    （evaluate_point_mask の戻り値）を持つ辞書。
    """
    s0 = matrix_24[("C0", "P0")]
    scree_map = {
        cid: _scree_viable(matrix_24[(cid, "P_rock_both")])
        for cid in CANDIDATE_ORDER
    }

    eligible = []
    trace = []
    for cid in CANDIDATE_ORDER:
        rep = "both" if scree_map[cid] else "face"
        candidates_p = [
            "P_tree",
            f"P_rock_{rep}",
            f"P_full_{rep}",
        ]
        if cid != "C0":
            candidates_p.insert(0, "P0")

        for pid in candidates_p:
            entry = matrix_24[(cid, pid)]
            t_safe = _tree_safe(entry, s0)
            t_ok = _t_eligible(entry, s0)
            r_ok = _r_eligible(pid, entry)
            delta_h_tree = entry["tree"]["counts"]["hit"] - s0["tree"]["counts"]["hit"]
            sc = _score(entry, s0)

            if pid in ("P0", "P_tree"):
                is_elig = t_ok
            elif pid.startswith("P_rock_"):
                is_elig = t_safe and r_ok and (t_ok or delta_h_tree >= -2)
            else:
                is_elig = t_ok and r_ok

            row = {
                "candidate_id": cid,
                "policy_id": pid,
                "scree_viable": scree_map[cid],
                "tree_safe": t_safe,
                "t_eligible": t_ok,
                "r_eligible": r_ok,
                "delta_h_tree": delta_h_tree,
                "score": sc,
                "eligible": is_elig,
            }
            trace.append(row)
            if is_elig:
                eligible.append(row)

    if not eligible:
        return {
            "scree_viable": scree_map,
            "trace": trace,
            "eligible": [],
            "tiny_best": None,
            "base_best": None,
            "selected": None,
        }

    def rank_key(row):
        return (-row["score"], _CANDIDATE_RANK[row["candidate_id"]], _POLICY_RANK[row["policy_id"]])

    tiny_pool = [r for r in eligible if r["candidate_id"] in ("C0", "C1", "C2")]
    base_pool = [r for r in eligible if r["candidate_id"] == "C3"]
    tiny_best = min(tiny_pool, key=rank_key) if tiny_pool else None
    base_best = min(base_pool, key=rank_key) if base_pool else None

    if base_best is None:
        selected = tiny_best
    elif tiny_best is None:
        selected = base_best
    elif base_best["score"] >= tiny_best["score"] + 3:
        selected = base_best
    else:
        selected = tiny_best

    return {
        "scree_viable": scree_map,
        "trace": trace,
        "eligible": eligible,
        "tiny_best": tiny_best,
        "base_best": base_best,
        "selected": selected,
    }


def required_review_configs(selected_candidate: str, selected_policy: str, eligible_pairs) -> list:
    """計画§4.2(D)および§6.1に1対1一致するブラインド目視対象(config_role, candidate, policy)列。"""
    c = selected_candidate
    p = selected_policy
    eligible_set = set(eligible_pairs)
    configs = [("baseline_v3", "C0", "P0"), ("selected_v4", c, p)]
    if p == "P_full_both":
        configs.extend([
            ("fallback_full_face_v4", c, "P_full_face"),
            ("fallback_tree_v4", c, "P_tree"),
            ("fallback_rock_both_v4", c, "P_rock_both"),
            ("fallback_rock_face_v4", c, "P_rock_face"),
        ])
    elif p == "P_full_face":
        configs.extend([
            ("fallback_tree_v4", c, "P_tree"),
            ("fallback_rock_face_v4", c, "P_rock_face"),
        ])
    elif p == "P_rock_both":
        configs.append(("fallback_rock_face_v4", c, "P_rock_face"))
        if c != "C0" and (c, "P0") in eligible_set:
            configs.append(("fallback_p0_tree_v4", c, "P0"))
    elif p == "P_rock_face":
        if c != "C0" and (c, "P0") in eligible_set:
            configs.append(("fallback_p0_tree_v4", c, "P0"))
    return configs


def _fallback_evaluation_sequence(selected_candidate: str, selected_policy: str, has_p0_tree: bool):
    """計画§4.2(D)の事前定義フォールバック判定列を返す。"""
    p = selected_policy
    if p == "P_full_both":
        return [
            ("selected_v4", "P_full_both", ("T", "R"), "PASS_FULL"),
            ("fallback_full_face_v4", "P_full_face", ("T", "R"), "PASS_FULL"),
            ("fallback_tree_v4", "P_tree", ("T",), "PASS_TREE_ONLY"),
            ("fallback_rock_both_v4", "P_rock_both", ("R",), "PASS_ROCK_ONLY"),
            ("fallback_rock_face_v4", "P_rock_face", ("R",), "PASS_ROCK_ONLY"),
        ]
    if p == "P_full_face":
        return [
            ("selected_v4", "P_full_face", ("T", "R"), "PASS_FULL"),
            ("fallback_tree_v4", "P_tree", ("T",), "PASS_TREE_ONLY"),
            ("fallback_rock_face_v4", "P_rock_face", ("R",), "PASS_ROCK_ONLY"),
        ]
    if p == "P_tree":
        return [("selected_v4", "P_tree", ("T",), "PASS_TREE_ONLY")]
    if p == "P0":
        return [("selected_v4", "P0", ("T",), "PASS_TREE_ONLY")]
    if p == "P_rock_both":
        seq = [
            ("selected_v4", "P_rock_both", ("T", "R"), "PASS_FULL"),
            ("fallback_rock_face_v4", "P_rock_face", ("T", "R"), "PASS_FULL"),
            ("selected_v4", "P_rock_both", ("R",), "PASS_ROCK_ONLY"),
            ("fallback_rock_face_v4", "P_rock_face", ("R",), "PASS_ROCK_ONLY"),
        ]
        if has_p0_tree and selected_candidate != "C0":
            seq.append(("fallback_p0_tree_v4", "P0", ("T",), "PASS_TREE_ONLY"))
        return seq
    if p == "P_rock_face":
        seq = [
            ("selected_v4", "P_rock_face", ("T", "R"), "PASS_FULL"),
            ("selected_v4", "P_rock_face", ("R",), "PASS_ROCK_ONLY"),
        ]
        if has_p0_tree and selected_candidate != "C0":
            seq.append(("fallback_p0_tree_v4", "P0", ("T",), "PASS_TREE_ONLY"))
        return seq
    raise ValueError(f"未対応の方針IDです: {p}")


def summarize_region_series(records_by_role: dict, baseline_records: list, target_records: list):
    """計画§4.3.2の領域目視感度4系列を算出する。"""
    def _agg(recs, mode):
        stage = corr = wrong = 0
        for r in recs:
            v = r["verdict"]
            if mode == "amb_excluded" and v == "曖昧":
                continue
            stage += 1
            if v == "正しい" or (mode == "amb_as_correct" and v == "曖昧"):
                corr += 1
            else:
                wrong += 1
        return {
            "stage": stage, "correct": corr, "wrong": wrong,
            "precision": _safe_div(corr, stage),
        }

    result = {}
    for mode in ("primary_conservative", "amb_excluded", "amb_as_correct", "amb_as_wrong"):
        result[mode] = {
            "baseline": _agg(baseline_records, mode),
            "target": _agg(target_records, mode),
            "by_role": {
                role: _agg([r for r in target_records if r["label"] == role], mode)
                for role in EVAL_ROLES
            },
        }
    return result


def _index_region_verdicts(records):
    """(image_number, label) -> (stratum, verdict)"""
    index = {}
    for r in records:
        index[(int(r["image_number"]), r["label"])] = (r["stratum"], r["verdict"])
    return index


def _check_config_gates(
    policy_id: str,
    base_region_records: list,
    target_region_records: list,
    point_s0: dict,
    point_s: dict,
    safety_s: dict,
    point_empty_rf_images: set,
) -> dict:
    base_idx = _index_region_verdicts(base_region_records)
    tgt_idx = _index_region_verdicts(target_region_records)

    def _counts(idx):
        stage = Counter()
        corr = Counter()
        wrong = Counter()
        wrong_by_sg = Counter()
        for (_, lbl), (stratum, v) in idx.items():
            stage[lbl] += 1
            if v == "正しい":
                corr[lbl] += 1
            else:
                wrong[lbl] += 1
                wrong_by_sg[(lbl, stratum)] += 1
        return stage, corr, wrong, wrong_by_sg

    b_stage, b_corr, b_wrong, b_wsg = _counts(base_idx)
    t_stage, t_corr, t_wrong, t_wsg = _counts(tgt_idx)

    # G2
    g2_tree_strata = all(
        t_wsg[("tree", g)] <= b_wsg[("tree", g)] for g in STRATA_SORTED
    )
    g2_exist_roles = all(t_wrong[r] <= b_wrong[r] for r in EXIST_ROLES)
    g2_exist_strata = all(
        sum(t_wsg[(r, g)] for r in EXIST_ROLES) <= sum(b_wsg[(r, g)] for r in EXIST_ROLES)
        for g in STRATA_SORTED
    )
    disabled = DISABLED_ROLES_BY_POLICY[policy_id]
    g2_disabled_zero = all(t_stage[r] == 0 for r in disabled)
    scree_enabled = policy_id in ("P_rock_both", "P_full_both")
    if scree_enabled:
        g2_scree = (
            t_stage["rock_scree"] >= 1
            and t_corr["rock_scree"] * 1000 >= 800 * t_stage["rock_scree"]
            and all(t_wsg[("rock_scree", g)] == 0 for g in ROCK_NEGATIVE_STRATA)
        )
    else:
        g2_scree = True
    g2_pass = (
        g2_tree_strata and g2_exist_roles and g2_exist_strata
        and g2_disabled_zero and g2_scree
    )

    # G3
    g3_pass = safety_s["rock_pixels_on_mountain_or_hill"] == 0

    # G4
    n_corr_exist_s0 = sum(b_corr[r] for r in EXIST_ROLES)
    k_reg_exist = sum(
        1
        for (img, lbl), (_, v0) in base_idx.items()
        if lbl in EXIST_ROLES and v0 == "正しい"
        and tgt_idx.get((img, lbl), (None, None))[1] != "正しい"
    )
    k_reg_limit = max(2, (n_corr_exist_s0 * 8) // 100)
    g4_safety = (
        safety_s["sky_overlap_pixels"] == 0
        and safety_s["person_overlap_pixels"] == 0
        and safety_s["multi_role_pixels"] == 0
        and safety_s["partition_exact"]
    )
    g4_reg = k_reg_exist <= k_reg_limit
    g4_pass = g4_safety and g4_reg

    # Axis T
    tc0 = point_s0["tree"]["counts"]
    tc = point_s["tree"]["counts"]
    t_recall_gain = (tc["hit"] - tc0["hit"]) * 1000 >= 80 * tc0["n_pos"]
    t_miss_cut = tc0["miss"] > 0 and (tc0["miss"] - tc["miss"]) * 1000 >= 150 * tc0["miss"]
    t_fpr_ok = tc0["n_neg"] > 0 and (tc["fp"] - tc0["fp"]) * 1000 <= 10 * tc0["n_neg"]
    axis_t_pass = (t_recall_gain or t_miss_cut) and t_fpr_ok

    # Axis R
    r_corr_ok = t_corr["rock_face"] >= 6
    r_prec_ok = (
        t_stage["rock_face"] >= 6
        and t_corr["rock_face"] * 1000 >= 800 * t_stage["rock_face"]
    )
    r_neg_zero = all(t_wsg[("rock_face", g)] == 0 for g in ROCK_NEGATIVE_STRATA)
    axis_r_pass = r_corr_ok and r_prec_ok and r_neg_zero

    diag_rf_empty = sum(
        1
        for (img, lbl), (_, v) in tgt_idx.items()
        if lbl == "rock_face" and img in point_empty_rf_images and v != "正しい"
    )

    return {
        "G2": {
            "passed": g2_pass,
            "tree_strata_ok": g2_tree_strata,
            "exist_roles_ok": g2_exist_roles,
            "exist_strata_ok": g2_exist_strata,
            "disabled_zero_ok": g2_disabled_zero,
            "scree_ok": g2_scree,
        },
        "G3": {
            "passed": g3_pass,
            "rock_pixels_on_mountain_or_hill": safety_s["rock_pixels_on_mountain_or_hill"],
        },
        "G4": {
            "passed": g4_pass,
            "safety_ok": g4_safety,
            "k_reg_exist": k_reg_exist,
            "k_reg_limit": k_reg_limit,
            "n_corr_exist_s0": n_corr_exist_s0,
        },
        "Axis_T": {
            "passed": axis_t_pass,
            "recall_gain_ok": t_recall_gain,
            "miss_cut_ok": t_miss_cut,
            "fpr_ok": t_fpr_ok,
            "t_hit_s0": tc0["hit"],
            "t_hit_s": tc["hit"],
            "t_miss_s0": tc0["miss"],
            "t_miss_s": tc["miss"],
            "fp_s0": tc0["fp"],
            "fp_s": tc["fp"],
            "n_pos": tc0["n_pos"],
            "n_neg": tc0["n_neg"],
        },
        "Axis_R": {
            "passed": axis_r_pass,
            "n_corr": t_corr["rock_face"],
            "n_stage": t_stage["rock_face"],
            "neg_strata_zero": r_neg_zero,
            "diag_rock_face_wrong_on_point_empty_images": diag_rf_empty,
        },
    }


def evaluate_gates_and_verdict(
    *,
    selected_candidate: str,
    selected_policy: str,
    has_p0_tree: bool,
    g1_inputs: dict,
    region_records_by_config_role: dict,
    point_metrics_by_config_role: dict,
    safety_by_config_role: dict,
    point_empty_rf_images=(),
) -> dict:
    """計画§4.2のG1〜G4・軸T・軸Rと§4.2(D)事前定義フォールバック列を機械判定する。"""
    n_points = g1_inputs["total_points"]
    n_units = g1_inputs["total_units"]
    g1_completeness = (
        g1_inputs["delivery_errors"] == 0
        and g1_inputs["point_missing"] == 0
        and g1_inputs["point_dup"] == 0
        and g1_inputs["region_missing"] == 0
        and g1_inputs["region_dup"] == 0
    )
    g1_ambiguity = (
        g1_inputs["n_amb_points"] * 1000 <= 200 * n_points
        and g1_inputs["n_tree_pos_points"] >= 100
        and g1_inputs["n_tree_neg_points"] > 0
        and n_units > 0
        and g1_inputs["n_amb_units"] * 1000 <= 200 * n_units
    )
    g1_detail = {
        "passed": g1_completeness and g1_ambiguity,
        "completeness_ok": g1_completeness,
        "ambiguity_ok": g1_ambiguity,
        **g1_inputs,
    }
    if not g1_completeness:
        return {
            "overall_verdict": "FAIL",
            "adopted_configuration": None,
            "G1": g1_detail,
            "evaluations": [],
        }
    if not g1_ambiguity:
        return {
            "overall_verdict": "INCONCLUSIVE_HOLD",
            "adopted_configuration": None,
            "G1": g1_detail,
            "evaluations": [],
        }

    base_region = region_records_by_config_role["baseline_v3"]
    point_s0 = point_metrics_by_config_role["baseline_v3"]
    empty_rf_set = set(point_empty_rf_images)
    seq = _fallback_evaluation_sequence(selected_candidate, selected_policy, has_p0_tree)

    evaluations = []
    for config_role, policy_id, req_axes, verdict in seq:
        gates = _check_config_gates(
            policy_id,
            base_region,
            region_records_by_config_role[config_role],
            point_s0,
            point_metrics_by_config_role[config_role],
            safety_by_config_role[config_role],
            empty_rf_set,
        )
        hard_ok = gates["G2"]["passed"] and gates["G3"]["passed"] and gates["G4"]["passed"]
        axes_ok = all(gates[f"Axis_{ax}"]["passed"] for ax in req_axes)
        step_passed = hard_ok and axes_ok
        evaluations.append({
            "config_role": config_role,
            "candidate_id": selected_candidate,
            "policy_id": policy_id,
            "required_axes": list(req_axes),
            "target_verdict": verdict,
            "passed": step_passed,
            "gates": gates,
        })
        if step_passed:
            method, version = POLICY_CONFIGS[policy_id]
            return {
                "overall_verdict": verdict,
                "adopted_configuration": {
                    "candidate_id": selected_candidate,
                    "policy_id": policy_id,
                    "config_role": config_role,
                    "method": method,
                    "version": version,
                    "policy_hash": region_policy.policy_hash(version),
                },
                "G1": g1_detail,
                "evaluations": evaluations,
            }

    return {
        "overall_verdict": "FAIL",
        "adopted_configuration": None,
        "G1": g1_detail,
        "evaluations": evaluations,
    }


def build_official_summary(
    *,
    recorded_at: str,
    verdict_result: dict,
    frozen_sha256: dict,
    image_cluster_diagnostics: dict,
    point_comparison_3_series: dict,
    region_comparison_4_series: dict,
    by_stratum: dict,
    by_role: dict,
    stage_diagnostics_48: dict,
) -> dict:
    """計画§7.2.4の official-summary-181.json を構築し識別子ゼロを検証して返す。"""
    summary = {
        "schema_version": 1,
        "issue": 181,
        "recorded_at": recorded_at,
        "overall_verdict": verdict_result["overall_verdict"],
        "adopted_configuration": verdict_result["adopted_configuration"],
        "pr_created": False,
        "threshold_or_criteria_changed": False,
        "frozen_sha256": frozen_sha256,
        "gates": {
            "G1": verdict_result["G1"],
            "evaluations": verdict_result["evaluations"],
        },
        "image_cluster_diagnostics": image_cluster_diagnostics,
        "point_comparison_3_series": point_comparison_3_series,
        "region_comparison_4_series": region_comparison_4_series,
        "by_stratum": by_stratum,
        "by_role": by_role,
        "stage_diagnostics_48": stage_diagnostics_48,
    }
    return assert_no_identifiers(summary)


def render_official_markdown(summary: dict) -> str:
    """official-summary-181.json から識別子を含まない公式レポートMarkdownを生成する。"""
    assert_no_identifiers(summary)
    adopted = summary["adopted_configuration"]
    adopted_line = (
        f"`{adopted['candidate_id']} / {adopted['policy_id']} "
        f"({adopted['method']}, {adopted['version']})`"
        if adopted else "`null`（不採用）"
    )
    lines = [
        "# Issue #181 公式評価結果",
        "",
        f"- **記録日時**：`{summary['recorded_at']}`",
        f"- **最終判定（`overall_verdict`）**：`{summary['overall_verdict']}`",
        f"- **採用構成**：{adopted_line}",
        "- **基準変更有無（`threshold_or_criteria_changed`）**："
        f"`{summary['threshold_or_criteria_changed']}`",
        f"- **PR 作成済み（`pr_created`）**：`{summary['pr_created']}`",
        "",
        "## ゲート評価結果",
        "",
        f"- **G1**：`{'PASS' if summary['gates']['G1']['passed'] else 'FAIL/HOLD'}`",
    ]
    for ev in summary["gates"]["evaluations"]:
        g = ev["gates"]
        lines.append(
            f"- `{ev['config_role']}` (`{ev['candidate_id']}/{ev['policy_id']}` -> "
            f"`{ev['target_verdict']}`): **{'PASS' if ev['passed'] else 'FAIL'}** "
            f"(G2={g['G2']['passed']}, G3={g['G3']['passed']}, G4={g['G4']['passed']}, "
            f"Axis_T={g['Axis_T']['passed']}, Axis_R={g['Axis_R']['passed']})"
        )
    text = "\n".join(lines) + "\n"
    assert_no_identifiers(text)
    return text
