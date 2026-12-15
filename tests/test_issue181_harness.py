"""Issue #181 評価ハーネス（抽選・点格子・HTML検証・アブレーション・選出・判定）の回帰テスト。"""

import hashlib
import io
import os

import numpy as np
import pytest
from bench.issue181 import evaluate, html_ui, sampling, spec
from bench.issue182.render import render_four_panel
from PIL import Image

from colorstats.analyze import region_policy


def _jpeg_bytes(w=64, h=48, color=(80, 120, 60)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG")
    return buf.getvalue()


def _make_cand(cid, title="landscape view", categories=(), artist="Alice"):
    return {
        "canonical_source_id": cid,
        "title": title,
        "categories": list(categories),
        "artist": artist,
    }


def test_keyword_exclusion_uses_word_boundaries():
    # 部分文字列（Woodstock, Rockhampton）は誤爆しない
    assert not sampling.is_excluded_by_keywords(
        "non_tree_non_rock_negative", "Woodstock meadow near Rockhampton", ["Plains"]
    )
    # アンダースコア正規化後の単語境界一致は除外
    assert sampling.is_excluded_by_keywords(
        "rock_face_cliff", "Granite_cliff_in_forest.jpg", []
    )
    assert sampling.is_excluded_by_keywords(
        "wooded_mountain_no_rock", "Green_mountain.jpg", ["Rock_face_views"]
    )


def test_two_pass_non_erosion_priority_and_author_cap():
    pass1 = {s: [] for s in spec.STRATA_PRIORITY}
    # 層2〜6 は第1パスで12件ちょうど確保
    for s in spec.STRATA_PRIORITY[1:]:
        for i in range(12):
            pass1[s].append(_make_cand(f"wikimedia_commons:pageid:{s}:{i}", artist=f"auth_{i}"))
    # 層1 (rock_scree_talus) は第1パスで10件のみ（不足）
    for i in range(10):
        pass1["rock_scree_talus"].append(
            _make_cand(f"wikimedia_commons:pageid:scree1:{i}", artist=f"sa_{i}")
        )
    # 第2パスで層1のクエリに層4 (wooded_mountain_no_rock) の既確定IDが混入しても奪われない
    locked_from_s4 = pass1["wooded_mountain_no_rock"][0]["canonical_source_id"]
    pass2 = {
        "rock_scree_talus": [
            _make_cand(locked_from_s4, artist="other"),
            # 同一作者3件→2件上限で2件のみ残る
            _make_cand("wikimedia_commons:pageid:scree2:a", artist="SameAuthor"),
            _make_cand("wikimedia_commons:pageid:scree2:b", artist="SameAuthor"),
            _make_cand("wikimedia_commons:pageid:scree2:c", artist="SameAuthor"),
            # 作者不明3件は候補固有キーで全件残る
            _make_cand("wikimedia_commons:pageid:scree2:u1", artist="unknown"),
            _make_cand("wikimedia_commons:pageid:scree2:u2", artist=""),
        ]
    }
    res = sampling.select_stratified_pools(pass1, pass2_by_stratum=pass2)
    assert len(res["selected"]) == 48
    assert [r["number"] for r in res["selected"]] == list(range(1, 49))
    assert len(res["pools"]["wooded_mountain_no_rock"]) == 12
    assert any(
        r["canonical_source_id"] == locked_from_s4
        for r in res["pools"]["wooded_mountain_no_rock"]
    )
    scree_ids = {r["canonical_source_id"] for r in res["pools"]["rock_scree_talus"]}
    assert locked_from_s4 not in scree_ids
    assert len(scree_ids) == 14  # 10 + 2(SameAuthor上限) + 2(unknown)

    # UI表示順の決定論性
    order1 = sampling.ui_display_order(range(1, 49))
    order2 = sampling.ui_display_order(range(1, 49))
    assert order1 == order2
    assert len(order1) == 48
    assert order1[0]["display_id"] == "P01" and order1[-1]["display_id"] == "P48"


def test_point_grid_deterministic_and_unique():
    pts1 = sampling.generate_image_points("a" * 64, 512, 384)
    pts2 = sampling.generate_image_points("a" * 64, 512, 384)
    assert pts1 == pts2
    assert len(pts1) == 25
    assert len({(p["x"], p["y"]) for p in pts1}) == 25
    assert all(0 <= p["x"] < 512 and 0 <= p["y"] < 384 for p in pts1)
    with pytest.raises(ValueError):
        sampling.generate_image_points("a" * 64, 24, 50)


def test_point_and_region_html_and_validator_security(tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "raw").mkdir(parents=True)
    raw_bytes = _jpeg_bytes(64, 48, (30, 90, 40))
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    (bundle / "raw" / "P01.jpg").write_bytes(raw_bytes)

    prep_bytes = _jpeg_bytes(64, 48, (35, 95, 45))
    pts = sampling.generate_image_points(hashlib.sha256(prep_bytes).hexdigest(), 64, 48)
    point_html = html_ui.build_point_review_html(
        [
            {
                "display_id": "P01",
                "prep_bytes": prep_bytes,
                "raw_relpath": "raw/P01.jpg",
                "raw_sha256": raw_sha,
                "width": 64,
                "height": 48,
                "points": pts,
            }
        ],
        bundle,
    )
    assert html_ui.validate_interactive_html(point_html, bundle) == 2

    # 領域UI + render_four_panel
    (bundle / "panels").mkdir()
    mask = np.zeros((48, 64), dtype=bool)
    mask[10:30, 15:45] = True
    panel_bytes = render_four_panel(prep_bytes, mask, panel_size=(128, 96))
    panel_sha = hashlib.sha256(panel_bytes).hexdigest()
    (bundle / "panels" / "U001.png").write_bytes(panel_bytes)
    region_html = html_ui.build_region_review_html(
        [
            {
                "unit_id": "U001",
                "label": "tree",
                "panel_relpath": "panels/U001.png",
                "panel_sha256": panel_sha,
            }
        ],
        bundle,
    )
    assert html_ui.validate_interactive_html(region_html, bundle) == 1

    # セキュリティ違反をすべて拒否
    bad_cases = [
        point_html.replace(html_ui.INTERACTIVE_CSP, "default-src *"),
        point_html.replace("</body>", '<iframe src="x"></iframe></body>'),
        point_html.replace("</body>", '<script src="evil.js"></script></body>'),
        point_html.replace("</body>", "<script>fetch('/x')</script></body>"),
        point_html.replace(
            "</body>", '<img src="https://example.com/a.jpg" data-sha256="x"></body>'
        ),
        point_html.replace("</body>", '<img src="../secret.jpg" data-sha256="x"></body>'),
        point_html.replace("</body>", '<img src="raw/..P01.jpg" data-sha256="x"></body>'),
        point_html.replace(raw_sha, "0" * 64),
        point_html.replace("</body>", "<p>12345678-1234-1234-1234-123456789abc</p></body>"),
        point_html.replace("</body>", '<p>src="//example.com/a.js"</p></body>'),
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            html_ui.validate_interactive_html(bad, bundle)

    # シンボリックリンクによるバンドル外脱出の拒否（Windows権限等で作成可能時のみ実行）
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(raw_bytes)
    link_path = bundle / "raw" / "link.jpg"
    try:
        os.symlink(outside, link_path)
    except OSError:
        link_path = None
    if link_path is not None:
        escaped_html = point_html.replace("raw/P01.jpg", "raw/link.jpg")
        with pytest.raises(ValueError):
            html_ui.validate_interactive_html(escaped_html, bundle)


def test_point_and_region_answer_parsers_and_ambiguity_guard():
    lines = [html_ui.POINT_HEADER]
    point_keys = {}
    for img in range(1, 49):
        stratum = spec.STRATA_SORTED[(img - 1) // 8]
        for pt in range(1, 26):
            key = f"P{img:02d}-{pt:02d}"
            lbl = "tree" if pt <= 5 else ("ambiguous" if pt == 25 else "other_ground")
            lines.append(f"{key}: {lbl}")
            point_keys[key] = {"image_number": img, "point_index": pt, "stratum": stratum}
    text = "\n".join(lines) + "\n"
    parsed = html_ui.parse_point_answers(text)
    assert len(parsed) == 1200

    summary = html_ui.summarize_point_truth(
        parsed,
        point_keys,
        plan_sha256="a" * 64,
        point_grid_sha256="b" * 64,
        point_answers_sha256="c" * 64,
    )
    assert summary["ambiguity_guard"]["passed"] is True
    assert summary["ambiguity_guard"]["ambiguous_points"] == 48
    assert summary["ambiguity_guard"]["tree_positive_points"] == 240

    # 異常停止ガード：ambiguous > 240 で failed
    parsed_high_amb = {
        k: ("ambiguous" if i < 241 else v) for i, (k, v) in enumerate(parsed.items())
    }
    summary_bad = html_ui.summarize_point_truth(
        parsed_high_amb, point_keys, plan_sha256="a" * 64,
        point_grid_sha256="b" * 64, point_answers_sha256="c" * 64,
    )
    assert summary_bad["ambiguity_guard"]["passed"] is False

    # 不正な点回答
    with pytest.raises(ValueError):
        html_ui.parse_point_answers("\ufeff" + text)
    with pytest.raises(ValueError):
        html_ui.parse_point_answers(text.replace("P01-01:", "P00-01:"))
    with pytest.raises(ValueError):
        html_ui.parse_point_answers(text.replace("P48-25:", "P49-25:"))

    # 領域回答（理由任意）
    reg_text = f"{html_ui.REGION_HEADER}\nU001: 正しい\nU002: 誤り；背景の誤検出\nU003: 曖昧\n"
    reg_parsed = html_ui.parse_region_answers(reg_text, ["U001", "U002", "U003"])
    assert reg_parsed["U001"] == {"verdict": "正しい", "reason": ""}
    assert reg_parsed["U002"] == {"verdict": "誤り", "reason": "背景の誤検出"}
    with pytest.raises(ValueError):
        html_ui.parse_region_answers(reg_text, ["U001", "U002"])


def _dummy_point_entry(
    tree_hit, tree_fp, rf_hit=0, rf_fp=0, rf_hit_imgs=0, rf_neg_fp=0, rs_hit=0, rs_fp=0
):
    n_pos_t, n_neg_t = 200, 900
    n_pos_r, n_neg_r = 40, 1060
    return {
        "tree": {
            "counts": {
                "n_pos": n_pos_t, "n_neg": n_neg_t, "n_amb": 100,
                "hit": tree_hit, "miss": n_pos_t - tree_hit, "fp": tree_fp,
                "det_amb": 0, "det_total": tree_hit + tree_fp, "hit_images": 16,
                "fp_by_stratum": {s: 0 for s in spec.STRATA_SORTED},
            }
        },
        "rock_face": {
            "counts": {
                "n_pos": n_pos_r, "n_neg": n_neg_r, "n_amb": 100,
                "hit": rf_hit, "miss": n_pos_r - rf_hit, "fp": rf_fp,
                "det_amb": 0, "det_total": rf_hit + rf_fp, "hit_images": rf_hit_imgs,
                "fp_by_stratum": {
                    s: (rf_neg_fp if s == "wooded_mountain_no_rock" else 0)
                    for s in spec.STRATA_SORTED
                },
            }
        },
        "rock_scree": {
            "counts": {
                "n_pos": 30, "n_neg": 1070, "n_amb": 100,
                "hit": rs_hit, "miss": 30 - rs_hit, "fp": rs_fp,
                "det_amb": 0, "det_total": rs_hit + rs_fp, "hit_images": 4,
                "fp_by_stratum": {s: 0 for s in spec.STRATA_SORTED},
            }
        },
    }


def test_selection_algorithm_margin_tiebreak_and_empty_fail():
    base = _dummy_point_entry(tree_hit=100, tree_fp=10)
    matrix = {(c, p): base for c in spec.CANDIDATE_ORDER for p in spec.POLICY_ORDER}

    # 全不適格 → selected=None
    res_empty = evaluate.select_best_configuration(matrix)
    assert res_empty["selected"] is None

    # C1/P_tree (+20 hit) vs C3/P_tree (+22 hit: 差+2点 < +3点 → C1 を選出)
    matrix[("C1", "P_tree")] = _dummy_point_entry(tree_hit=120, tree_fp=10)
    matrix[("C3", "P_tree")] = _dummy_point_entry(tree_hit=122, tree_fp=10)
    res_tiny = evaluate.select_best_configuration(matrix)
    assert res_tiny["selected"]["candidate_id"] == "C1"
    assert res_tiny["selected"]["policy_id"] == "P_tree"

    # C3/P_tree (+23 hit: 差+3点 → C3 を選出)
    matrix[("C3", "P_tree")] = _dummy_point_entry(tree_hit=123, tree_fp=10)
    res_base = evaluate.select_best_configuration(matrix)
    assert res_base["selected"]["candidate_id"] == "C3"
    assert res_base["selected"]["policy_id"] == "P_tree"

    # 完全同点タイブレーク: C0/P_tree vs C1/P_tree → C0 優先
    matrix[("C3", "P_tree")] = base
    matrix[("C0", "P_tree")] = _dummy_point_entry(tree_hit=120, tree_fp=10)
    res_tie = evaluate.select_best_configuration(matrix)
    assert res_tie["selected"]["candidate_id"] == "C0"


def test_gates_verdict_fallback_and_report_no_identifiers():
    # P_full_face 選出時に rock_face だけ失敗 → fallback_tree_v4 で PASS_TREE_ONLY へ段階降格
    p_s0 = _dummy_point_entry(tree_hit=100, tree_fp=10)
    p_full = _dummy_point_entry(tree_hit=125, tree_fp=10, rf_hit=10, rf_fp=1, rf_hit_imgs=6)
    p_tree = _dummy_point_entry(tree_hit=125, tree_fp=10)

    base_regions = [
        {"image_number": i, "stratum": "wooded_mountain_no_rock",
         "label": "tree", "verdict": "正しい"}
        for i in range(41, 49)
    ]
    full_regions = [
        *base_regions,
        # rock_face が負例層で1件誤り → 軸R不合格
        {"image_number": 41, "stratum": "wooded_mountain_no_rock",
         "label": "rock_face", "verdict": "誤り"},
        *[
            {"image_number": i, "stratum": "rock_face_cliff",
             "label": "rock_face", "verdict": "正しい"}
            for i in range(9, 15)
        ],
    ]
    tree_regions = list(base_regions)

    safety_ok = {
        "rock_pixels_on_mountain_or_hill": 0,
        "sky_overlap_pixels": 0,
        "person_overlap_pixels": 0,
        "multi_role_pixels": 0,
        "partition_exact": True,
    }
    g1_ok = {
        "delivery_errors": 0, "point_missing": 0, "point_dup": 0,
        "region_missing": 0, "region_dup": 0,
        "total_points": 1200, "n_amb_points": 50,
        "n_tree_pos_points": 200, "n_tree_neg_points": 950,
        "total_units": 80, "n_amb_units": 5,
    }

    res = evaluate.evaluate_gates_and_verdict(
        selected_candidate="C1",
        selected_policy="P_full_face",
        has_p0_tree=False,
        g1_inputs=g1_ok,
        region_records_by_config_role={
            "baseline_v3": base_regions,
            "selected_v4": full_regions,
            "fallback_tree_v4": tree_regions,
            "fallback_rock_face_v4": full_regions,
        },
        point_metrics_by_config_role={
            "baseline_v3": p_s0,
            "selected_v4": p_full,
            "fallback_tree_v4": p_tree,
            "fallback_rock_face_v4": p_full,
        },
        safety_by_config_role={
            "baseline_v3": safety_ok,
            "selected_v4": safety_ok,
            "fallback_tree_v4": safety_ok,
            "fallback_rock_face_v4": safety_ok,
        },
    )
    assert res["overall_verdict"] == "PASS_TREE_ONLY"
    assert res["adopted_configuration"]["policy_id"] == "P_tree"
    assert res["adopted_configuration"]["version"] == region_policy.V4_TREE_VERSION

    # G1③ のみ未達 → INCONCLUSIVE_HOLD
    g1_amb = {**g1_ok, "n_amb_points": 241}
    res_hold = evaluate.evaluate_gates_and_verdict(
        selected_candidate="C1",
        selected_policy="P_tree",
        has_p0_tree=False,
        g1_inputs=g1_amb,
        region_records_by_config_role={"baseline_v3": base_regions, "selected_v4": tree_regions},
        point_metrics_by_config_role={"baseline_v3": p_s0, "selected_v4": p_tree},
        safety_by_config_role={"baseline_v3": safety_ok, "selected_v4": safety_ok},
    )
    assert res_hold["overall_verdict"] == "INCONCLUSIVE_HOLD"

    summary = evaluate.build_official_summary(
        recorded_at="2026-12-15T15:00:00Z",
        verdict_result=res,
        frozen_sha256={"plan_sha256": "a" * 64},
        image_cluster_diagnostics={},
        point_comparison_3_series={},
        region_comparison_4_series={},
        by_stratum={},
        by_role={},
        stage_diagnostics_48={},
    )
    md = evaluate.render_official_markdown(summary)
    assert "PASS_TREE_ONLY" in md


def test_cpu_ablation_and_cluster_bootstrap_smoke():
    semantic = np.full((32, 32), 16, dtype=np.uint8)
    semantic[:, 16:] = 34
    tree_m = np.zeros((32, 32), dtype=bool)
    tree_m[:, :16] = True
    rock_m = np.zeros((32, 32), dtype=bool)
    rock_m[:, 16:] = True
    images_data = {
        1: {
            "semantic": semantic,
            "rows": [("vegetation_tree_canopy", tree_m, 0.8), ("rock_face", rock_m, 0.7)],
        }
    }
    truth_points = [
        {"image_number": 1, "point_index": 1, "stratum": "tree_rock_boundary",
         "x": 4, "y": 4, "label": "tree"},
        {"image_number": 1, "point_index": 2, "stratum": "tree_rock_boundary",
         "x": 20, "y": 4, "label": "rock_face"},
    ]
    labels = ["vegetation_tree_canopy", "rock_face"]
    r_v3 = evaluate.evaluate_configuration_on_images(
        images_data, truth_points, region_policy.GROUND_V3_VERSION, labels=labels
    )
    r_v4 = evaluate.evaluate_configuration_on_images(
        images_data, truth_points, region_policy.V4_FULL_FACE_VERSION, labels=labels
    )
    assert r_v3["point_metrics"]["tree"]["counts"]["hit"] == 0
    assert r_v4["point_metrics"]["tree"]["counts"]["hit"] == 1
    assert r_v4["point_metrics"]["rock_face"]["counts"]["hit"] == 1
    assert r_v4["safety"]["rock_pixels_on_mountain_or_hill"] == 0

    diag = evaluate.image_cluster_tree_diagnostics(
        truth_points, r_v3["eff_values"]["tree"], r_v4["eff_values"]["tree"], iterations=500
    )
    assert diag["improved_images"] == 1
    assert diag["bootstrap_ci_95"] == [1.0, 1.0]
