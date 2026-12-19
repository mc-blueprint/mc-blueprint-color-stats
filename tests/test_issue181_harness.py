"""Issue #181 評価ハーネス（抽選・繰上げ・HTML検証・漏洩・アブレーション・判定）の回帰テスト。"""

import hashlib
import io
import os
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
from bench.issue181 import evaluate, html_ui, privacy, sampling, spec
from bench.issue182.render import render_four_panel
from PIL import Image

from colorstats.analyze import region_policy


def _jpeg_bytes(w=64, h=48, color=(80, 120, 60), orientation=1):
    buf = io.BytesIO()
    img = Image.new("RGB", (w, h), color)
    exif = img.getexif()
    if orientation != 1:
        exif[274] = orientation
        img.save(buf, format="JPEG", exif=exif)
    else:
        img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_cand(
    pageid,
    title="landscape view",
    categories=(),
    artist="Alice",
    *,
    license_name="cc-by-4.0",
    mime="image/jpeg",
    width=1024,
    height=768,
    size_bytes=500_000,
    image_url=None,
    source_url=None,
    sha1=None,
):
    cid = f"wikimedia_commons:pageid:{pageid}"
    return {
        "canonical_source_id": cid,
        "native_id": str(pageid),
        "title": title,
        "categories": list(categories),
        "artist": artist,
        "license": license_name,
        "license_url": "https://creativecommons.org/licenses/by/4.0/",
        "source_url": source_url or f"https://commons.wikimedia.org/wiki/File:Sample_{pageid}.jpg",
        "image_url": image_url or f"https://upload.wikimedia.org/wikipedia/commons/a/ab/Sample_{pageid}.jpg",
        "mime": mime,
        "width": width,
        "height": height,
        "size_bytes": size_bytes,
        "sha1": sha1 or f"{int(pageid):040x}",
    }


def test_keyword_exclusion_word_boundaries_and_consecutive_underscores():
    assert not sampling.is_excluded_by_keywords(
        "non_tree_non_rock_negative", "Woodstock meadow near Rockhampton", ["Plains"]
    )
    assert sampling.is_excluded_by_keywords(
        "rock_face_cliff", "Granite_cliff_in_forest.jpg", []
    )
    assert sampling.is_excluded_by_keywords(
        "wooded_mountain_no_rock", "Green_mountain.jpg", ["Rock__face_views"]
    )
    assert sampling.is_excluded_by_keywords(
        "rock_scree_talus", "Coat___of___arms_stone.jpg", []
    )


def test_artist_unescape_exclusion_normalization_and_eligibility():
    # HTMLエンティティ復号とPD作者の固有キー化
    assert sampling.normalize_artist("Unknown&nbsp;author") == "unknown author"
    c_unk = _make_cand(101, artist="Unknown&nbsp;author")
    c_pd = _make_cand(102, artist="Public Domain", license_name="pd-old-100")
    assert sampling.author_key(c_unk) == "__unknown__:wikimedia_commons:pageid:101"
    assert sampling.author_key(c_pd) == "__unknown__:wikimedia_commons:pageid:102"

    # URL正規化（utm_*除去・スキーム/ホスト小文字化）・SHA-1小文字化・pageid<->native_id相互照合
    cand = _make_cand(
        200,
        source_url="HTTPS://Commons.Wikimedia.Org/wiki/File:A.jpg#top",
        image_url="https://upload.wikimedia.org/wikipedia/commons/a/ab/A.jpg?utm_source=commons.wikimedia.org&utm_medium=web",
        sha1="ABCDEF0123456789ABCDEF0123456789ABCDEF01",
    )
    assert sampling.is_excluded_candidate(cand, {"native_ids": ["200"]})
    assert sampling.is_excluded_candidate(
        cand, {"canonical_source_ids": ["wikimedia_commons:pageid:200"]}
    )
    assert sampling.is_excluded_candidate(
        cand, {"source_urls": ["https://commons.wikimedia.org/wiki/File:A.jpg"]}
    )
    assert sampling.is_excluded_candidate(
        cand, {"image_urls": ["https://upload.wikimedia.org/wikipedia/commons/a/ab/A.jpg"]}
    )
    assert sampling.is_excluded_candidate(
        cand, {"sha1s": ["abcdef0123456789abcdef0123456789abcdef01"]}
    )
    assert not sampling.is_excluded_candidate(cand, {"native_ids": ["999"]})

    # §2.2 適格判定
    assert sampling.is_eligible_metadata(_make_cand(300))
    assert not sampling.is_eligible_metadata(_make_cand(301, mime="image/webp"))
    assert not sampling.is_eligible_metadata(_make_cand(302, width=639, height=800))
    assert not sampling.is_eligible_metadata(_make_cand(303, size_bytes=25_000_001))
    assert not sampling.is_eligible_metadata(
        _make_cand(304, image_url="https://upload.wikimedia.org/wikipedia/commons/archive/a/b.jpg")
    )
    assert not sampling.is_eligible_metadata(_make_cand(305, license_name="cc-by-nc-4.0"))


def test_query_commons_stratum_uses_exact_query_and_clshow_not_hidden():
    seen_urls = []

    class FakeClient:
        policy = {"maxlag": 5}

        def _get(self, url):
            seen_urls.append(url)
            qs = parse_qs(urlsplit(url).query)
            if qs.get("list") == ["search"]:
                return {"query": {"search": [{"pageid": 555, "title": "File:Cliff.jpg"}]}}
            if "clcontinue" in qs:
                return {
                    "query": {
                        "pages": [{"pageid": 555, "categories": [{"title": "Category:Granite"}]}]
                    }
                }
            return {
                "continue": {"clcontinue": "555|Granite", "continue": "||"},
                "query": {
                    "pages": [{
                        "pageid": 555,
                        "title": "File:Cliff.jpg",
                        "categories": [{"title": "Category:Cliffs"}],
                        "imageinfo": [{
                            "url": "https://upload.wikimedia.org/wikipedia/commons/1/11/Cliff.jpg",
                            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Cliff.jpg",
                            "mime": "image/jpeg",
                            "width": 1200,
                            "height": 800,
                            "size": 123456,
                            "sha1": "AABBCC",
                            "extmetadata": {
                                "Artist": {"value": "<a href='x'>Bob</a>"},
                                "License": {"value": "cc-by-4.0"},
                                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"},
                            },
                        }],
                    }]
                },
            }

    rows = sampling.query_commons_stratum(FakeClient(), "granite rock cliff face")
    assert len(rows) == 1
    assert rows[0]["canonical_source_id"] == "wikimedia_commons:pageid:555"
    assert rows[0]["categories"] == ["Category:Cliffs", "Category:Granite"]
    assert rows[0]["sha1"] == "aabbcc"

    search_qs = parse_qs(urlsplit(seen_urls[0]).query)
    assert search_qs["srsearch"] == ["granite rock cliff face"]
    assert "filetype:bitmap" not in search_qs["srsearch"][0]
    for meta_url in seen_urls[1:]:
        meta_qs = parse_qs(urlsplit(meta_url).query)
        assert meta_qs["clshow"] == ["!hidden"]


def test_two_pass_non_erosion_priority_author_cap_and_replacements():
    pass1 = {s: [] for s in spec.STRATA_PRIORITY}
    pid = 1000
    # 層2〜6 は第1パスで12件ちょうど確保
    for s in spec.STRATA_PRIORITY[1:]:
        for _ in range(12):
            pass1[s].append(_make_cand(pid, artist=f"auth_{pid}"))
            pid += 1
    # 層1 (rock_scree_talus) は第1パスで10件のみ（不足）＋層2と重複ヒット1件（層1が優先1で奪う）
    dup_in_p1 = pass1["tree_rock_boundary"][0]
    pass1["tree_rock_boundary"].append(_make_cand(pid, artist=f"auth_{pid}"))
    pid += 1
    pass1["rock_scree_talus"].append(dup_in_p1)
    for _ in range(9):
        pass1["rock_scree_talus"].append(_make_cand(pid, artist=f"sa_{pid}"))
        pid += 1

    # 第2パスで層1のクエリに層4の既確定IDが混入しても奪われない
    locked_from_s4 = pass1["wooded_mountain_no_rock"][0]["canonical_source_id"]
    locked_pid = int(locked_from_s4.split(":")[-1])
    pass2 = {
        "rock_scree_talus": [
            _make_cand(locked_pid, artist="other"),
            _make_cand(pid, artist="SameAuthor"),
            _make_cand(pid + 1, artist="SameAuthor"),
            _make_cand(pid + 2, artist="SameAuthor"),
            _make_cand(pid + 3, artist="Unknown&nbsp;author"),
            _make_cand(pid + 4, artist="", license_name="pd"),
        ]
    }
    res = sampling.select_stratified_pools(pass1, pass2_by_stratum=pass2)
    assert len(res["selected"]) == 48
    assert [r["number"] for r in res["selected"]] == list(range(1, 49))
    assert any(
        r["canonical_source_id"] == dup_in_p1["canonical_source_id"]
        for r in res["pools"]["rock_scree_talus"]
    )
    assert any(
        r["canonical_source_id"] == locked_from_s4
        for r in res["pools"]["wooded_mountain_no_rock"]
    )
    scree_ids = {r["canonical_source_id"] for r in res["pools"]["rock_scree_talus"]}
    assert locked_from_s4 not in scree_ids
    assert len(scree_ids) == 14

    # プール不足時は例外
    with pytest.raises(ValueError, match="有効プールが下限"):
        sampling.select_stratified_pools({s: [] for s in spec.STRATA_PRIORITY})

    # §2.4 繰上げ規則：rank 1失敗・rank 2重複SHA・rank 3極端アスペクト→rank 9,10,11へ繰上げ
    first_stratum = spec.STRATA_SORTED[0]
    def fake_fetcher(cand):
        r = cand["rank"]
        if cand["stratum"] == first_stratum:
            if r == 1:
                raise RuntimeError("HTTP 500")
            if r == 2:
                return {"raw_sha256": "dead" * 16, "input_sha256": f"i{r:063d}",
                        "width": 512, "height": 384, "exif_orientation": 1}
            if r == 3:
                return {"raw_sha256": f"r{cand['canonical_source_id']}",
                        "input_sha256": f"i{cand['canonical_source_id']}",
                        "width": 20, "height": 512, "exif_orientation": 1}
        cid = cand["canonical_source_id"]
        return {
            "raw_sha256": hashlib.sha256(f"raw:{cid}".encode()).hexdigest(),
            "input_sha256": hashlib.sha256(f"inp:{cid}".encode()).hexdigest(),
            "width": 512,
            "height": 384,
            "exif_orientation": 1,
        }

    rep = sampling.resolve_replacements(
        res["pools"], fake_fetcher, existing_raw_sha256=["dead" * 16]
    )
    assert len(rep["selected"]) == 48
    assert [r["reason"] for r in rep["replacement_log"]] == [
        "fetch_or_prep_error:RuntimeError",
        "duplicate_raw_sha256",
        "extreme_aspect_ratio",
    ]
    first_ranks = [r["rank"] for r in rep["selected"] if r["stratum"] == first_stratum]
    assert first_ranks == [4, 5, 6, 7, 8, 9, 10, 11]

    # UI表示順の決定論性
    order1 = sampling.ui_display_order(range(1, 49))
    assert order1 == sampling.ui_display_order(range(1, 49))
    assert order1[0]["display_id"] == "P01" and order1[-1]["display_id"] == "P48"


def test_point_grid_deterministic_25x25_boundary_and_unique():
    for w, h in ((512, 384), (25, 25), (25, 512)):
        pts = sampling.generate_image_points("a" * 64, w, h)
        assert pts == sampling.generate_image_points("a" * 64, w, h)
        assert len(pts) == 25
        assert len({(p["x"], p["y"]) for p in pts}) == 25
        for p in pts:
            x0, x1 = (p["col"] * w) // 5, ((p["col"] + 1) * w) // 5
            y0, y1 = (p["row"] * h) // 5, ((p["row"] + 1) * h) // 5
            assert x0 < p["x"] < x1
            assert y0 < p["y"] < y1
    with pytest.raises(ValueError):
        sampling.generate_image_points("a" * 64, 24, 50)


def test_point_and_region_html_validator_prep_checks_and_leakage(tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "raw").mkdir(parents=True)
    raw_bytes = _jpeg_bytes(64, 48, (30, 90, 40))
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    (bundle / "raw" / "P01.jpg").write_bytes(raw_bytes)

    prep_bytes = _jpeg_bytes(30, 30, (35, 95, 45))
    pts = sampling.generate_image_points(hashlib.sha256(prep_bytes).hexdigest(), 30, 30)
    point_html = html_ui.build_point_review_html(
        [{
            "display_id": "P01",
            "prep_bytes": prep_bytes,
            "raw_relpath": "raw/P01.jpg",
            "raw_sha256": raw_sha,
            "width": 30,
            "height": 30,
            "points": pts,
        }],
        bundle,
    )
    assert html_ui.validate_interactive_html(point_html, bundle) == 2
    assert 'clone.removeAttribute("id")' in point_html
    assert "Math.min(40, item.w)" in point_html

    # prep 実寸不一致・EXIF orientation != 1 を拒否
    with pytest.raises(ValueError, match="実寸"):
        html_ui.build_point_review_html(
            [{
                "display_id": "P01", "prep_bytes": prep_bytes,
                "raw_relpath": "raw/P01.jpg", "raw_sha256": raw_sha,
                "width": 64, "height": 48, "points": pts,
            }],
            bundle,
        )
    rot_bytes = _jpeg_bytes(30, 30, (35, 95, 45), orientation=6)
    with pytest.raises(ValueError, match="EXIF"):
        html_ui.build_point_review_html(
            [{
                "display_id": "P01", "prep_bytes": rot_bytes,
                "raw_relpath": "raw/P01.jpg", "raw_sha256": raw_sha,
                "width": 30, "height": 30, "points": pts,
            }],
            bundle,
        )

    # 領域UI + render_four_panel
    (bundle / "panels").mkdir()
    mask = np.zeros((30, 30), dtype=bool)
    mask[5:20, 5:20] = True
    panel_bytes = render_four_panel(prep_bytes, mask, panel_size=(128, 96))
    panel_sha = hashlib.sha256(panel_bytes).hexdigest()
    (bundle / "panels" / "U001.png").write_bytes(panel_bytes)
    region_html = html_ui.build_region_review_html(
        [{"unit_id": "U001", "label": "tree",
          "panel_relpath": "panels/U001.png", "panel_sha256": panel_sha}],
        bundle,
    )
    assert html_ui.validate_interactive_html(region_html, bundle) == 1

    # セキュリティ違反＋非単語境界ユーザー名＋wikimedia_commons:pageid:を拒否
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
        point_html.replace("</body>", "<p>wikimedia_commons:pageid:12345</p></body>"),
        point_html.replace("</body>", "<p>/tmp/secret</p></body>"),
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            html_ui.validate_interactive_html(bad, bundle)

    with pytest.raises(ValueError, match="OSユーザー名"):
        html_ui.validate_interactive_html(
            point_html.replace("</body>", "<p>prefix_secretuser99</p></body>"),
            bundle,
            extra_forbidden_users=("secretuser",),
        )
    with pytest.raises(ValueError, match="禁止識別子キー"):
        privacy.assert_no_leakage({"canonical_source_id": "x"})

    outside = tmp_path / "outside.jpg"
    outside.write_bytes(raw_bytes)
    link_path = bundle / "raw" / "link.jpg"
    try:
        os.symlink(outside, link_path)
    except OSError:
        link_path = None
    if link_path is not None:
        with pytest.raises(ValueError):
            html_ui.validate_interactive_html(
                point_html.replace("raw/P01.jpg", "raw/link.jpg"), bundle
            )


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
        parsed, point_keys, plan_sha256="a" * 64,
        point_grid_sha256="b" * 64, point_answers_sha256="c" * 64,
    )
    assert summary["ambiguity_guard"]["passed"] is True

    parsed_high_amb = {
        k: ("ambiguous" if i < 241 else v) for i, (k, v) in enumerate(parsed.items())
    }
    summary_bad = html_ui.summarize_point_truth(
        parsed_high_amb, point_keys, plan_sha256="a" * 64,
        point_grid_sha256="b" * 64, point_answers_sha256="c" * 64,
    )
    assert summary_bad["ambiguity_guard"]["passed"] is False

    for bad_text in (
        "\ufeff" + text,
        text.replace("P01-01:", "P00-01:"),
        text.replace("P48-25:", "P49-25:"),
    ):
        with pytest.raises(ValueError):
            html_ui.parse_point_answers(bad_text)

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


def test_point_mask_3_series_semantic_confusion_and_stage_drop():
    pts = [
        {"image_number": 1, "point_index": 1,
         "stratum": "wooded_mountain_no_rock", "label": "tree"},
        {"image_number": 1, "point_index": 2,
         "stratum": "wooded_mountain_no_rock", "label": "other_ground"},
        {"image_number": 1, "point_index": 3,
         "stratum": "wooded_mountain_no_rock", "label": "ambiguous"},
        {"image_number": 1, "point_index": 4,
         "stratum": "rock_face_cliff", "label": "rock_face"},
    ]
    # det_amb > 0 の 3 系列差を確認
    mv = {(1, 1): True, (1, 2): False, (1, 3): True, (1, 4): False}
    pm = evaluate.evaluate_point_mask(pts, mv, "tree")
    assert pm["series"]["primary_conservative"]["precision"] == pytest.approx(0.5)
    assert pm["series"]["amb_excluded"]["precision"] == pytest.approx(1.0)
    assert pm["series"]["amb_as_fn_and_fp"]["fpr"] == pytest.approx(1 / 3)
    with pytest.raises(KeyError):
        evaluate.evaluate_point_mask(pts, {(1, 1): True}, "tree")

    sem = evaluate.semantic_confusion_and_diagnostics(
        pts, {(1, 1): 16, (1, 2): 9, (1, 3): 4, (1, 4): 34}
    )
    assert sem["semantic_tree_on_mountain_hill_rate"] == 1.0
    assert sem["semantic_rock_face_on_34_rate"] == 1.0

    # stage_drop_points: 他role採択画素を other_role_adopted に分類
    drop = evaluate.stage_drop_points(
        pts,
        raw_values={(1, 1): True, (1, 2): False, (1, 3): False, (1, 4): True},
        effective_values={(1, 1): False, (1, 2): False, (1, 3): False, (1, 4): False},
        exclusion_values={},
        target_role="rock_face",
        other_effective_values={(1, 4): True},
    )
    assert drop["other_role_adopted"] == 1
    assert drop["semantic_mismatch"] == 0


def test_selection_algorithm_all_branches_and_required_review_configs():
    base = _dummy_point_entry(tree_hit=100, tree_fp=10)
    matrix = {(c, p): base for c in spec.CANDIDATE_ORDER for p in spec.POLICY_ORDER}

    assert evaluate.select_best_configuration(matrix)["selected"] is None

    # P_rock_face: delta_h_tree == -2 は適格、-3 は不適格
    matrix[("C1", "P_rock_face")] = _dummy_point_entry(
        tree_hit=98, tree_fp=10, rf_hit=10, rf_fp=1, rf_hit_imgs=5
    )
    matrix[("C2", "P_rock_face")] = _dummy_point_entry(
        tree_hit=97, tree_fp=10, rf_hit=12, rf_fp=0, rf_hit_imgs=5
    )
    res_rock = evaluate.select_best_configuration(matrix)
    assert res_rock["selected"]["candidate_id"] == "C1"
    assert res_rock["selected"]["policy_id"] == "P_rock_face"
    # Score の負差分クリップ（fp減少しても加点されない）確認
    assert res_rock["selected"]["score"] == (98 - 100) + 10 - 5 * (0 + 1)

    # scree_viable 独立判定 + 同候補内方針タイブレーク (P0 > P_tree)
    matrix[("C1", "P_rock_both")] = _dummy_point_entry(
        tree_hit=98, tree_fp=10, rf_hit=10, rf_fp=1, rf_hit_imgs=5, rs_hit=8, rs_fp=0
    )
    res_scree = evaluate.select_best_configuration(matrix)
    assert res_scree["scree_viable"]["C1"] is True
    assert res_scree["selected"]["policy_id"] == "P_rock_both"

    # C1/P0 と C1/P_tree が完全同点 → P0 優先
    matrix[("C1", "P0")] = _dummy_point_entry(tree_hit=120, tree_fp=10)
    matrix[("C1", "P_tree")] = _dummy_point_entry(tree_hit=120, tree_fp=10)
    assert evaluate.select_best_configuration(matrix)["selected"]["policy_id"] == "P0"

    # C3 +2点差ならtiny、+3点差ならC3
    matrix[("C3", "P_tree")] = _dummy_point_entry(tree_hit=122, tree_fp=10)
    assert evaluate.select_best_configuration(matrix)["selected"]["candidate_id"] == "C1"
    matrix[("C3", "P_tree")] = _dummy_point_entry(tree_hit=123, tree_fp=10)
    assert evaluate.select_best_configuration(matrix)["selected"]["candidate_id"] == "C3"

    # required_review_configs 全パターン
    assert [r[0] for r in evaluate.required_review_configs("C1", "P_full_both", set())] == [
        "baseline_v3", "selected_v4", "fallback_full_face_v4",
        "fallback_tree_v4", "fallback_rock_both_v4", "fallback_rock_face_v4",
    ]
    rb_cfg = evaluate.required_review_configs("C1", "P_rock_both", {("C1", "P0")})
    assert [r[0] for r in rb_cfg] == [
        "baseline_v3", "selected_v4", "fallback_rock_face_v4", "fallback_p0_tree_v4",
    ]
    rf_cfg = evaluate.required_review_configs("C1", "P_rock_face", {("C1", "P0")})
    assert [r[0] for r in rf_cfg] == [
        "baseline_v3", "selected_v4", "fallback_p0_tree_v4",
    ]

    # prepare_deduplicated_review_units の stage="final_role" 統一重複排除
    units = evaluate.prepare_deduplicated_review_units([
        {"key": "1/baseline_v3/tree", "image_number": 1, "stratum": "wooded_mountain_no_rock",
         "stage": "baseline_v3", "label": "tree", "mask_sha256": "abc"},
        {"key": "1/selected_v4/tree", "image_number": 1, "stratum": "wooded_mountain_no_rock",
         "stage": "selected_v4", "label": "tree", "mask_sha256": "abc"},
    ])
    assert len(units) == 1
    assert units[0]["unit_id"] == "U001"
    assert len(units[0]["member_keys"]) == 2


def test_region_series_strict_index_gates_fallbacks_and_full_markdown():
    base_regions = [
        {"image_number": i, "stratum": "wooded_mountain_no_rock",
         "label": "tree", "verdict": "正しい"}
        for i in range(41, 49)
    ]
    # 曖昧を含む target で 4 感度系列と amb_excluded 退行除外を確認
    tgt_regions = [
        *base_regions[:-1],
        {"image_number": 48, "stratum": "wooded_mountain_no_rock",
         "label": "tree", "verdict": "曖昧"},
    ]
    series = evaluate.summarize_region_series(base_regions, tgt_regions)
    assert series["primary_conservative"]["regression_exist"] == 1
    assert series["amb_excluded"]["regression_exist"] == 0
    assert series["amb_as_correct"]["regression_exist"] == 0
    assert "tree" in series["primary_conservative"]["baseline_by_role"]

    # _index_region_verdicts の厳格検証
    for bad_rec in (
        [{"image_number": 1, "stratum": "wooded_mountain_no_rock",
          "label": "real_terrain/tree", "verdict": "正しい"}],
        [{"image_number": 1, "stratum": "bad_stratum", "label": "tree", "verdict": "正しい"}],
        [{"image_number": 1, "stratum": "wooded_mountain_no_rock",
          "label": "tree", "verdict": "OK"}],
        [base_regions[0], base_regions[0]],
    ):
        with pytest.raises(ValueError):
            evaluate.summarize_region_series(bad_rec, [])

    p_s0 = _dummy_point_entry(tree_hit=100, tree_fp=10)
    p_full = _dummy_point_entry(tree_hit=125, tree_fp=10, rf_hit=10, rf_fp=1, rf_hit_imgs=6)
    p_tree = _dummy_point_entry(tree_hit=125, tree_fp=10)
    rf_ok = [
        {"image_number": i, "stratum": "rock_face_cliff", "label": "rock_face", "verdict": "正しい"}
        for i in range(9, 15)
    ]
    # 点空画像上の誤り領域は参考診断のみ（軸Rハード条件外）
    rf_with_point_empty_wrong = [
        *rf_ok,
        {"image_number": 33, "stratum": "tree_rock_boundary",
         "label": "rock_face", "verdict": "誤り"},
    ]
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

    # P_full_face 合格 + diag_rf_empty == 1 記録
    res_full = evaluate.evaluate_gates_and_verdict(
        selected_candidate="C1", selected_policy="P_full_face", has_p0_tree=False,
        g1_inputs=g1_ok,
        region_records_by_config_role={
            "baseline_v3": base_regions,
            "selected_v4": [*base_regions, *rf_with_point_empty_wrong],
            "fallback_tree_v4": base_regions,
            "fallback_rock_face_v4": [*base_regions, *rf_with_point_empty_wrong],
        },
        point_metrics_by_config_role={
            "baseline_v3": p_s0, "selected_v4": p_full,
            "fallback_tree_v4": p_tree, "fallback_rock_face_v4": p_full,
        },
        safety_by_config_role={
            k: safety_ok
            for k in ("baseline_v3", "selected_v4", "fallback_tree_v4", "fallback_rock_face_v4")
        },
        point_empty_rf_images={33},
    )
    assert res_full["overall_verdict"] == "PASS_FULL"
    ev0 = res_full["evaluations"][0]["gates"]
    assert ev0["Axis_R"]["diag_rock_face_wrong_on_point_empty_images"] == 1
    assert "tree_wrong_by_stratum_s0" in ev0["G2"]

    # G1 total_points != 1200 → FAIL、単位曖昧 > 20% → INCONCLUSIVE_HOLD
    assert evaluate.evaluate_gates_and_verdict(
        selected_candidate="C1", selected_policy="P_tree", has_p0_tree=False,
        g1_inputs={**g1_ok, "total_points": 1199},
        region_records_by_config_role={"baseline_v3": base_regions, "selected_v4": base_regions},
        point_metrics_by_config_role={"baseline_v3": p_s0, "selected_v4": p_tree},
        safety_by_config_role={"baseline_v3": safety_ok, "selected_v4": safety_ok},
    )["overall_verdict"] == "FAIL"
    assert evaluate.evaluate_gates_and_verdict(
        selected_candidate="C1", selected_policy="P_tree", has_p0_tree=False,
        g1_inputs={**g1_ok, "n_amb_units": 17},
        region_records_by_config_role={"baseline_v3": base_regions, "selected_v4": base_regions},
        point_metrics_by_config_role={"baseline_v3": p_s0, "selected_v4": p_tree},
        safety_by_config_role={"baseline_v3": safety_ok, "selected_v4": safety_ok},
    )["overall_verdict"] == "INCONCLUSIVE_HOLD"

    # G3 (mountain/hill 上 1px) 違反 → FAIL
    assert evaluate.evaluate_gates_and_verdict(
        selected_candidate="C1", selected_policy="P_tree", has_p0_tree=False,
        g1_inputs=g1_ok,
        region_records_by_config_role={"baseline_v3": base_regions, "selected_v4": base_regions},
        point_metrics_by_config_role={"baseline_v3": p_s0, "selected_v4": p_tree},
        safety_by_config_role={
            "baseline_v3": safety_ok,
            "selected_v4": {**safety_ok, "rock_pixels_on_mountain_or_hill": 1},
        },
    )["overall_verdict"] == "FAIL"

    # 公式 Markdown に全感度系列・クラスタ診断・凍結 SHA・diag_rf_empty が出力される
    summary = evaluate.build_official_summary(
        recorded_at="2026-12-15T15:00:00Z",
        verdict_result=res_full,
        frozen_sha256={"plan_sha256": "a" * 64, "code_commit": "b" * 40},
        image_cluster_diagnostics={
            "improved_images": 10, "unchanged_images": 5, "worsened_images": 0,
            "median_delta": 0.12, "iqr_delta": 0.05, "bootstrap_ci_95": [0.08, 0.16],
        },
        point_comparison_3_series={
            "primary_conservative": {
                "recall": 0.8, "miss_rate": 0.2, "fpr": 0.01, "precision": 0.9,
            },
            "amb_excluded": {"recall": 0.8, "miss_rate": 0.2, "fpr": 0.01, "precision": 0.92},
            "amb_as_fn_and_fp": {"recall": 0.75, "miss_rate": 0.25, "fpr": 0.02, "precision": 0.9},
        },
        region_comparison_4_series=series,
        by_stratum={},
        by_role={},
        stage_diagnostics_48={},
    )
    md = evaluate.render_official_markdown(summary)
    for token in (
        "PASS_FULL", "plan_sha256", "diag_rf_empty=1",
        "primary_conservative", "amb_excluded", "amb_as_fn_and_fp",
        "amb_as_correct", "amb_as_wrong", "regression_exist=",
        "クラスターブートストラップ 95% CI",
    ):
        assert token in md


def test_build_ablation_matrix_and_stage_diagnostics_smoke():
    semantic = np.full((32, 32), 16, dtype=np.uint8)
    semantic[:, 16:] = 34
    tree_m = np.zeros((32, 32), dtype=bool)
    tree_m[:, :16] = True
    rock_m = np.zeros((32, 32), dtype=bool)
    rock_m[:, 16:] = True
    imgs = {
        1: {
            "stratum": "tree_rock_boundary",
            "semantic": semantic,
            "rows": [("vegetation_tree_canopy", tree_m, 0.8), ("rock_face", rock_m, 0.7)],
        }
    }
    images_by_cand = {cid: imgs for cid in spec.CANDIDATE_ORDER}
    truth_points = [
        {"image_number": 1, "point_index": 1, "stratum": "tree_rock_boundary",
         "x": 4, "y": 4, "label": "tree"},
        {"image_number": 1, "point_index": 2, "stratum": "tree_rock_boundary",
         "x": 20, "y": 4, "label": "rock_face"},
    ]
    labels = ["vegetation_tree_canopy", "rock_face"]

    ablation = evaluate.build_ablation_matrix(
        images_by_cand,
        truth_points,
        labels=labels,
        plan_sha256="a" * 64,
        code_commit="b" * 40,
        candidate_configs={"C0": {"model": "tiny"}},
        boot_iterations=200,
    )
    assert ablation["semantic_consistency_check"] is True
    assert len(ablation["combined_matrix_24"]) == 24
    assert "vegetation_tree_canopy" in ablation["raw_stage_metrics"]["C0"]["sublabel_metrics"]
    assert "tree_trunk" in ablation["raw_stage_metrics"]["C0"]["sublabel_metrics"]

    ev_v1 = evaluate.evaluate_configuration_on_images(
        imgs, truth_points, region_policy.VERSION, labels=labels
    )
    ev_v3 = evaluate.evaluate_configuration_on_images(
        imgs, truth_points, region_policy.GROUND_V3_VERSION, labels=labels
    )
    ev_v4 = evaluate.evaluate_configuration_on_images(
        imgs, truth_points, region_policy.V4_FULL_FACE_VERSION, labels=labels
    )
    diag = evaluate.build_stage_diagnostics_48(
        images_by_candidate=images_by_cand,
        eval_v1_c0=ev_v1,
        eval_v3_c0=ev_v3,
        eval_selected=ev_v4,
        retention_summary={"count": 1, "stopped_count": 0, "all_within_deadline": True},
    )
    assert diag["image_count"] == 1
    assert set(diag["policy_pixels_comparison"]) == {"reference_v1", "baseline_v3", "selected"}
    sel_roles = diag["policy_pixels_comparison"]["selected"]["role_effective_pixels"]
    assert "real_terrain/tree" in sel_roles
