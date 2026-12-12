"""Issue #182 VLM領域目視評価ハーネスのオフライン単体テスト。"""

import http.client
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from uuid import uuid4

import numpy as np
import pytest
from bench.issue182 import judge, render, sampling
from PIL import Image

from colorstats import retention


def _synthetic_prep_bytes(size=(160, 120)):
    w, h = size
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :, 0] = np.linspace(30, 220, w, dtype=np.uint8)[None, :]
    arr[:, :, 1] = np.linspace(40, 200, h, dtype=np.uint8)[:, None]
    arr[:, :, 2] = 90
    stream = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(stream, format="PNG")
    return stream.getvalue(), arr


def _rect_mask(size=(160, 120), box=(40, 30, 100, 80)):
    w, h = size
    x0, y0, x1, y1 = box
    mask = np.zeros((h, w), dtype=bool)
    mask[y0:y1, x0:x1] = True
    return mask


def _valid_vlm_response(**overrides):
    base = {
        "observed_content": "自然な草地が連続して写っている",
        "semantic_consistency": "correct",
        "over_detection": "none",
        "under_detection": "none",
        "boundary_accuracy": "accurate",
        "verdict": "correct",
        "confidence": "high",
        "reason_ja": "草地の範囲と境界が視覚的に一致している。",
    }
    base.update(overrides)
    return base


# --- render.py ---


def test_render_four_panel_in_memory_and_preserves_inner_rgb(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    prep_bytes, orig_arr = _synthetic_prep_bytes()
    mask = _rect_mask()

    spotlight = render.render_spotlight(render.load_prep_rgb(prep_bytes), mask)
    spot_arr = np.asarray(spotlight)
    # マスク内部のRGBは100%無変更
    np.testing.assert_array_equal(spot_arr[mask], orig_arr[mask])
    # マスク外部は減光または輪郭色で変化している
    assert not np.array_equal(spot_arr[~mask], orig_arr[~mask])

    png_bytes = render.render_four_panel(prep_bytes, mask)
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(png_bytes)) as img:
        assert img.format == "PNG"
        assert img.size == (render.PANEL_SIZE[0] * 2, render.PANEL_SIZE[1] * 2)
        assert len(img.getexif()) == 0
    # ディスクに派生画像ファイルを一切作成しない
    assert list(tmp_path.iterdir()) == []

    # PNGバイト列マスク入力とEXIF除去・Panel Dの拡大を検証
    mask_stream = io.BytesIO()
    Image.fromarray((mask.astype(np.uint8) * 255), mode="L").save(mask_stream, format="PNG")
    assert render.validate_mask(mask_stream.getvalue(), (160, 120)).sum() == mask.sum()

    small_img = Image.fromarray(orig_arr[:40, :40], mode="RGB")
    upscaled = render._fit(small_img, (380, 550), allow_upscale=True)
    # 40x40が380x380へ拡大され、背景色以外の範囲が原寸40pxを大きく上回る
    non_bg = np.any(np.asarray(upscaled) != render.BG_RGB, axis=-1)
    assert non_bg.sum() > 300 * 300


def test_render_rejects_bad_mask_and_exif_orientation():
    prep_bytes, orig_arr = _synthetic_prep_bytes((80, 60))
    wrong_shape = np.zeros((10, 10), dtype=bool)
    with pytest.raises(ValueError):
        render.render_four_panel(prep_bytes, wrong_shape)

    non_binary = np.full((60, 80), 128, dtype=np.uint8)
    with pytest.raises(ValueError):
        render.render_four_panel(prep_bytes, non_binary)

    img = Image.fromarray(orig_arr, mode="RGB")
    exif = img.getexif()
    exif[274] = 6
    stream = io.BytesIO()
    img.save(stream, format="JPEG", exif=exif)
    with pytest.raises(ValueError):
        render.load_prep_rgb(stream.getvalue())


def test_five_synthetic_degradations_and_micro_perturbation():
    mask = _rect_mask((160, 120), (40, 30, 100, 80))
    stats = render.mask_stats(mask)
    assert stats["connected_components"] == 1
    assert np.isclose(stats["area_ratio"], (60 * 50) / (160 * 120))

    # 1. ラベル入替（近縁・異種）
    assert render.label_swap("ground_grass", mode="near") == "ground_soil"
    assert render.label_swap("tree", mode="far") == "sand"
    assert render.label_swap("rock_face", mode="near") != "rock_face"

    # 2. 異領域・背景差替え
    bg_transplanted = render.mask_transplant(mask)
    assert bg_transplanted.any()
    assert not (bg_transplanted & mask).any()
    donor = _rect_mask((160, 120), (110, 10, 150, 50))
    donor_transplanted = render.mask_transplant(mask, donor_mask=donor)
    np.testing.assert_array_equal(donor_transplanted, donor)

    # 3. 大幅膨張
    dilated = render.severe_dilation(mask)
    assert dilated.sum() > mask.sum() * 1.5
    assert (dilated & mask).sum() == mask.sum()

    # 4. 局所断片化（15%以下）
    cropped = render.partial_crop(mask)
    assert 0 < cropped.sum() <= int(mask.sum() * 0.15)
    assert (cropped & ~mask).sum() == 0

    # 5. 平行移動
    shifted = render.boundary_shift(mask)
    assert shifted.any()
    assert not np.array_equal(shifted, mask)
    assert (shifted & mask).sum() < mask.sum()

    # 6. 安定性対照（微小摂動：1px開閉で微小変化のみ）
    perturbed = render.micro_perturbation(mask)
    iou = (perturbed & mask).sum() / (perturbed | mask).sum()
    assert iou > 0.99


def test_degradation_strength_guards_and_boundary_shift_cases():
    empty = np.zeros((60, 80), dtype=bool)
    with pytest.raises(ValueError):
        render.mask_transplant(empty)
    with pytest.raises(ValueError):
        render.severe_dilation(empty)
    with pytest.raises(ValueError):
        render.partial_crop(empty)
    with pytest.raises(ValueError):
        render.boundary_shift(empty)

    # 水平横断マスク（地表典型）では上下移動が選ばれ境界が動く
    horiz = np.zeros((100, 160), dtype=bool)
    horiz[70:100, :] = True
    shifted_h = render.boundary_shift(horiz)
    iou_h = (horiz & shifted_h).sum() / (horiz | shifted_h).sum()
    assert iou_h <= render.MAX_DEGRADED_IOU
    assert shifted_h[:70, :].any()

    # 右端寄りマスクは左へ移動して面積維持率を確保
    right_edge = np.zeros((100, 160), dtype=bool)
    right_edge[30:70, 145:160] = True
    shifted_r = render.boundary_shift(right_edge)
    assert shifted_r.sum() / right_edge.sum() >= 0.30
    assert (right_edge & shifted_r).sum() == 0

    # 細長画像（shift >= min(h, w)）でもスライス例外で落ちない
    slim = np.zeros((20, 200), dtype=bool)
    slim[4:16, 40:120] = True
    shifted_s = render.boundary_shift(slim)
    assert shifted_s.any()

    # 大面積マスクの膨張不成立・極小マスクのpartial_crop・高重複ドナーは黙って通さない
    almost_full = np.ones((60, 80), dtype=bool)
    almost_full[0, 0] = False
    with pytest.raises(ValueError):
        render.severe_dilation(almost_full)

    tiny = np.zeros((60, 80), dtype=bool)
    tiny[0, :4] = True
    with pytest.raises(ValueError):
        render.partial_crop(tiny)

    base = _rect_mask((80, 60), (10, 10, 50, 40))
    almost_same = base.copy()
    almost_same[10, 10] = False
    with pytest.raises(ValueError):
        render.mask_transplant(base, donor_mask=almost_same)
    with pytest.raises(ValueError):
        render.mask_transplant(base, donor_mask=np.zeros_like(base))


# --- judge.py ---


def test_visual_rubric_excludes_internal_constraints_and_blind_prompt():
    for entry in judge.VISUAL_RUBRIC.values():
        assert "と判定された場所に限ります" not in entry["positive"]
        assert "と判定された場所に限ります" not in entry["negative"]
    prompt_old = judge.build_prompt(
        "ground_grass", stage="old", area_ratio=0.12, connected_components=2
    )
    prompt_new = judge.build_prompt(
        "ground_grass", stage="new", area_ratio=0.12, connected_components=2
    )
    assert prompt_old == prompt_new
    assert "final_role" in prompt_old
    assert "old" not in prompt_old and "new" not in prompt_old
    assert "草地" in prompt_old
    assert "畑・農地" in prompt_old


@pytest.mark.parametrize(
    "defect",
    [
        {"semantic_consistency": "wrong"},
        {"over_detection": "severe"},
        {"under_detection": "severe"},
        {"boundary_accuracy": "inaccurate"},
    ],
)
def test_self_contradiction_guard_strips_pass_vote(defect):
    result = judge.normalize_vote(_valid_vlm_response(**defect))
    assert result["self_contradiction"] is True
    assert result["vote"] == "AMB"


def test_ambiguous_aspect_demotes_high_confidence_and_blocks_pass_strict():
    result = judge.normalize_vote(_valid_vlm_response(over_detection="ambiguous"))
    assert result["confidence_demoted"] is True
    assert result["effective_confidence"] == "low"
    assert result["vote"] == "PASS_WEAK"


def test_normalize_vote_strict_weak_fail_and_logprob_threshold():
    strict = judge.normalize_vote(
        _valid_vlm_response(boundary_accuracy="minor_offset"), verdict_prob=0.90
    )
    assert strict["vote"] == "PASS_STRICT"
    assert strict["confidence_demoted"] is False

    low_prob = judge.normalize_vote(_valid_vlm_response(), verdict_prob=0.8999)
    assert low_prob["vote"] == "PASS_WEAK"
    assert low_prob["confidence_demoted"] is True
    assert low_prob["effective_confidence"] == "low"

    minor_over = judge.normalize_vote(_valid_vlm_response(over_detection="minor"))
    assert minor_over["vote"] == "PASS_WEAK"

    fail_strict = judge.normalize_vote(
        _valid_vlm_response(semantic_consistency="wrong", verdict="wrong", confidence="high")
    )
    assert fail_strict["vote"] == "FAIL"
    assert fail_strict["fail_strength"] == "FAIL_STRICT"

    invalid = judge.normalize_vote({"verdict": "correct"})
    assert invalid["schema_valid"] is False
    assert invalid["vote"] == "AMB"

    empty_obs = judge.normalize_vote(_valid_vlm_response(observed_content=""))
    assert empty_obs["schema_valid"] is False
    assert empty_obs["vote"] == "AMB"

    empty_reason = judge.normalize_vote(_valid_vlm_response(reason_ja=""))
    assert empty_reason["schema_valid"] is False
    assert empty_reason["vote"] == "AMB"


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("PASS_STRICT", "PASS_STRICT", "AUTO_PASS"),
        ("PASS_STRICT", "PASS_WEAK", "HUMAN_REVIEW"),
        ("PASS_STRICT", "AMB", "HUMAN_REVIEW"),
        ("PASS_STRICT", "FAIL", "HUMAN_REVIEW"),
        ("PASS_WEAK", "PASS_STRICT", "HUMAN_REVIEW"),
        ("PASS_WEAK", "PASS_WEAK", "HUMAN_REVIEW"),
        ("PASS_WEAK", "AMB", "HUMAN_REVIEW"),
        ("PASS_WEAK", "FAIL", "AUTO_FAIL_CANDIDATE"),
        ("AMB", "PASS_STRICT", "HUMAN_REVIEW"),
        ("AMB", "PASS_WEAK", "HUMAN_REVIEW"),
        ("AMB", "AMB", "HUMAN_REVIEW"),
        ("AMB", "FAIL", "AUTO_FAIL_CANDIDATE"),
        ("FAIL", "PASS_STRICT", "HUMAN_REVIEW"),
        ("FAIL", "PASS_WEAK", "AUTO_FAIL_CANDIDATE"),
        ("FAIL", "AMB", "AUTO_FAIL_CANDIDATE"),
        ("FAIL", "FAIL", "AUTO_FAIL"),
    ],
)
def test_asymmetric_merge_matrix(a, b, expected):
    merged = judge.merge_votes(a, b, area_ratio=0.05)
    assert merged["decision"] == expected


def test_merge_guards_tiny_region_and_old_only_regression():
    tiny = judge.merge_votes("PASS_STRICT", "PASS_STRICT", area_ratio=0.0019)
    assert tiny["decision"] == "HUMAN_REVIEW"
    assert tiny["reason"] == "tiny_region"

    exact_min = judge.merge_votes("PASS_STRICT", "PASS_STRICT", area_ratio=0.002)
    assert exact_min["decision"] == "AUTO_PASS"

    nan_area = judge.merge_votes("PASS_STRICT", "PASS_STRICT", area_ratio=float("nan"))
    assert nan_area["decision"] == "HUMAN_REVIEW"
    assert nan_area["reason"] == "tiny_region"

    old_only_cand = judge.merge_votes("FAIL", "AMB", area_ratio=0.05, old_only=True)
    assert old_only_cand["decision"] == "HUMAN_REVIEW"
    assert old_only_cand["reason"] == "old_only_regression_guard"

    old_only_weak = judge.merge_votes("FAIL", "PASS_WEAK", area_ratio=0.05, old_only=True)
    assert old_only_weak["decision"] == "HUMAN_REVIEW"
    assert old_only_weak["reason"] == "old_only_regression_guard"

    old_only_fail = judge.merge_votes("FAIL", "FAIL", area_ratio=0.05, old_only=True)
    assert old_only_fail["decision"] == "AUTO_FAIL"

    # normalize_vote の返り値辞書を直接 merge_votes へ渡す結合経路
    va = judge.normalize_vote(_valid_vlm_response(), verdict_prob=0.95)
    vb = judge.normalize_vote(_valid_vlm_response(), verdict_prob=0.92)
    assert judge.merge_votes(va, vb, area_ratio=0.05)["decision"] == "AUTO_PASS"


def test_call_openai_compat_vlm_mock_success_and_error():
    captured = {}

    class _FakeResponse:
        code = 200

        def __init__(self, payload):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _OkOpener:
        def open(self, req, timeout=120):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse({
                "choices": [{
                    "message": {"content": json.dumps(_valid_vlm_response())},
                    "logprobs": {
                        "content": [
                            {"token": '{"verdict":', "logprob": 0.0},
                            {"token": ' "correct"', "logprob": -0.05},
                            {"token": "}", "logprob": 0.0},
                        ]
                    },
                }]
            })

    res = judge.call_openai_compat_vlm(
        "http://127.0.0.1:8000/v1/chat/completions",
        model="qwen3-vl-8b",
        prompt="test prompt",
        image_png=b"\x89PNG\r\n\x1a\nfake",
        opener=_OkOpener(),
    )
    assert res["ok"] is True
    assert captured["body"]["temperature"] == 0.0
    assert captured["body"]["logprobs"] is True
    assert captured["body"]["response_format"]["type"] == "json_schema"
    assert np.isclose(res["verdict_prob"], np.exp(-0.05))
    assert judge.normalize_vote(res["response"], verdict_prob=res["verdict_prob"])["vote"] == (
        "PASS_STRICT"
    )

    for exc in (
        HTTPError("http://127.0.0.1:8000", 503, "unavailable", hdrs=None, fp=None),
        URLError("connection refused"),
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("closed"),
    ):
        class _FailOpener:
            def open(self, req, timeout=120, error=exc):
                raise error

        err = judge.call_openai_compat_vlm(
            "http://127.0.0.1:8000/v1/chat/completions",
            model="qwen3-vl-8b",
            prompt="test prompt",
            image_png=b"\x89PNG\r\n\x1a\nfake",
            opener=_FailOpener(),
        )
        assert err["ok"] is False
        assert err["verdict_prob"] is None
        assert judge.normalize_vote(err["response"])["vote"] == "AMB"

    class _BadDecodeResponse:
        code = 200

        def read(self):
            return b"\xff\xfe"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _BadDecodeOpener:
        def open(self, req, timeout=120):
            return _BadDecodeResponse()

    bad = judge.call_openai_compat_vlm(
        "http://127.0.0.1:8000/v1/chat/completions",
        model="qwen3-vl-8b",
        prompt="test prompt",
        image_png=b"\x89PNG\r\n\x1a\nfake",
        opener=_BadDecodeOpener(),
    )
    assert bad["ok"] is False
    assert judge.normalize_vote(bad["response"])["vote"] == "AMB"


def test_extract_verdict_prob_token_boundaries_and_invalid_logprobs():
    # キー・値結合トークン＋後続 reason_ja に "correct" を含む場合でも verdict 側を返す
    merged_choice = {
        "logprobs": {
            "content": [
                {"token": "{", "logprob": 0.0},
                {"token": '"verdict":"correct"', "logprob": -0.8},
                {"token": ',"reason_ja":"looks ', "logprob": 0.0},
                {"token": "correct", "logprob": -0.01},
                {"token": '"}', "logprob": 0.0},
            ]
        }
    }
    assert np.isclose(judge._extract_verdict_prob(merged_choice, "correct"), np.exp(-0.8))

    # 値のサブトークン分割は重なるトークンの logprob を合算
    split_choice = {
        "logprobs": {
            "content": [
                {"token": '{"verdict": "', "logprob": 0.0},
                {"token": "cor", "logprob": -0.1},
                {"token": "rect", "logprob": -0.2},
                {"token": '"}', "logprob": 0.0},
            ]
        }
    }
    assert np.isclose(judge._extract_verdict_prob(split_choice, "correct"), np.exp(-0.3))

    # 先行 observed_content に "verdict" を含んでもトップレベルの verdict のみを抽出
    obs_choice = {
        "logprobs": {
            "content": [
                {"token": '{"observed_content":"\\"verdict\\": \\"correct\\"",', "logprob": -0.01},
                {"token": '"semantic_consistency":"correct",', "logprob": -0.02},
                {"token": '"verdict":"', "logprob": 0.0},
                {"token": "correct", "logprob": -0.5},
                {"token": '"}', "logprob": 0.0},
            ]
        }
    }
    assert np.isclose(judge._extract_verdict_prob(obs_choice, "correct"), np.exp(-0.5))

    # 不正な logprob（bool・非有限・正値）は None
    for bad_lp in (True, False, float("inf"), float("-inf"), float("nan"), 0.1):
        bad_choice = {
            "logprobs": {
                "content": [
                    {"token": '{"verdict":"', "logprob": 0.0},
                    {"token": "correct", "logprob": bad_lp},
                    {"token": '"}', "logprob": 0.0},
                ]
            }
        }
        assert judge._extract_verdict_prob(bad_choice, "correct") is None


# --- sampling.py ---


def test_retention_hard_guard_rejects_expired_and_missing(monkeypatch):
    deadline = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
    now = deadline - timedelta(seconds=1)
    sampling.check_manifest_retention({"retention_until": deadline.isoformat()}, now=now)
    with pytest.raises(PermissionError):
        sampling.check_manifest_retention({"retention_until": deadline.isoformat()}, now=deadline)
    with pytest.raises(PermissionError):
        sampling.check_manifest_retention({}, now=deadline - timedelta(days=1))
    # サンプル個別短縮期限の超過を拒否
    with pytest.raises(PermissionError):
        sampling.check_manifest_retention(
            {
                "retention_until": (deadline + timedelta(days=5)).isoformat(),
                "samples": [{"number": 1, "retention_until": now.isoformat()}],
            },
            now=now,
        )
    # session指定時にsamples空・asset_id欠落を拒否、正常時はretention.assert_usableを呼ぶ
    with pytest.raises(PermissionError):
        sampling.check_manifest_retention(
            {"retention_until": deadline.isoformat(), "samples": []}, now=now, session=object()
        )
    with pytest.raises(PermissionError):
        sampling.check_manifest_retention(
            {"retention_until": deadline.isoformat(), "samples": [{"number": 1}]},
            now=now,
            session=object(),
        )
    called = []
    monkeypatch.setattr(
        retention,
        "assert_usable",
        lambda session, aid, *, images=False, now=None: called.append((aid, images)),
    )
    sample_id = uuid4()
    sampling.check_manifest_retention(
        {"retention_until": deadline.isoformat(), "samples": [{"asset_id": str(sample_id)}]},
        now=now,
        session=object(),
    )
    assert called == [(sample_id, True)]


def test_deduplicate_units_and_expand():
    records = [
        {"key": "1/old/tree/0", "image_number": 1, "stratum": "soil_grass",
         "stage": "old", "label": "tree", "mask_sha256": "aaa"},
        {"key": "1/new/tree/0", "image_number": 1, "stratum": "soil_grass",
         "stage": "new", "label": "tree", "mask_sha256": "aaa"},
        {"key": "1/old/ground_grass/0", "image_number": 1, "stratum": "soil_grass",
         "stage": "old", "label": "ground_grass", "mask_sha256": "bbb"},
    ]
    units = sampling.deduplicate_units(records)
    assert len(units) == 2
    tree_unit = next(u for u in units if u["label"] == "tree")
    grass_unit = next(u for u in units if u["label"] == "ground_grass")
    assert tree_unit["member_keys"] == ["1/new/tree/0", "1/old/tree/0"]
    assert tree_unit["old_only"] is False
    assert grass_unit["old_only"] is True

    expanded = sampling.expand_unit_results(
        units, {tree_unit["canonical_key"]: "AUTO_PASS", grass_unit["canonical_key"]: "AUTO_FAIL"}
    )
    assert expanded["1/old/tree/0"] == "AUTO_PASS"
    assert expanded["1/new/tree/0"] == "AUTO_PASS"
    assert expanded["1/old/ground_grass/0"] == "AUTO_FAIL"


def _make_population(n_images=58):
    strata = sampling.DEFAULT_STRATA
    units = []
    for img in range(1, n_images + 1):
        stratum = strata[(img - 1) % len(strata)]
        for idx, decision in enumerate(("AUTO_PASS", "HUMAN_REVIEW", "AUTO_FAIL")):
            units.append({
                "canonical_key": f"{img}/old/label{idx}/0",
                "member_keys": [f"{img}/old/label{idx}/0"],
                "image_number": img,
                "stratum": stratum,
                "label": f"label{idx}",
                "decision": decision,
                "old_only": decision == "AUTO_FAIL" and img % 2 == 0,
            })
    return units


def test_select_holdout_deterministic_quotas_and_one_per_image():
    units = _make_population(58)
    first = sampling.select_holdout(units)
    second = sampling.select_holdout(list(reversed(units)))
    assert first["blind_items"] == second["blind_items"]
    assert len(first["selected_units"]) == 36
    assert first["group_counts"] == {"AUTO_PASS": 18, "HUMAN_REVIEW": 10, "AUTO_FAIL": 8}
    assert first["unique_images"] == 36
    assert first["second_pass_used"] is False
    # 盲検提示は画像番号昇順でVLM区分を含まない
    nums = [item["image_number"] for item in first["blind_items"]]
    assert nums == sorted(nums)
    assert all("decision" not in item for item in first["blind_items"])
    # AUTO_FAIL枠はold_only優先
    fail_units = [u for u in first["selected_units"] if u["decision"] == "AUTO_FAIL"]
    assert all(u["old_only"] for u in fail_units)


def test_select_holdout_second_pass_and_fallback_order():
    # AUTO_PASSが10件しかなく、残余8件はHUMAN_REVIEW優先で補充される
    units = []
    strata = sampling.DEFAULT_STRATA
    for i in range(1, 11):
        units.append({
            "canonical_key": f"{i}/old/p/0", "member_keys": [f"{i}/old/p/0"],
            "image_number": i, "stratum": strata[i % 5], "label": "tree",
            "decision": "AUTO_PASS", "old_only": False,
        })
    for i in range(11, 31):
        units.append({
            "canonical_key": f"{i}/old/h/0", "member_keys": [f"{i}/old/h/0"],
            "image_number": i, "stratum": strata[i % 5], "label": "ground_grass",
            "decision": "HUMAN_REVIEW", "old_only": False,
        })
    for i in range(31, 41):
        units.append({
            "canonical_key": f"{i}/old/f/0", "member_keys": [f"{i}/old/f/0"],
            "image_number": i, "stratum": strata[i % 5], "label": "sand",
            "decision": "AUTO_FAIL_CANDIDATE", "old_only": False,
        })
    result = sampling.select_holdout(units)
    assert len(result["selected_units"]) == 36
    assert result["group_counts"] == {"AUTO_PASS": 10, "HUMAN_REVIEW": 18, "AUTO_FAIL": 8}
    assert result["shortfall"] == 0
    assert result["unselected_auto_pass"] == 0
    assert result["unique_images"] == 36

    # 少数画像（20枚）しかない場合は第2パス（最大2件/画像）が発動
    small_units = _make_population(20)
    small_res = sampling.select_holdout(small_units)
    assert len(small_res["selected_units"]) == 36
    assert small_res["second_pass_used"] is True
    counts = {}
    for u in small_res["selected_units"]:
        counts[u["image_number"]] = counts.get(u["image_number"], 0) + 1
    assert max(counts.values()) <= 2

    # 同一画像にAUTO_PASSが3件集中すると未抽出AUTO_PASSとshortfallが明示される
    clustered = [
        {"canonical_key": f"1/old/l{i}/0", "member_keys": [f"1/old/l{i}/0"],
         "image_number": 1, "stratum": "soil_grass", "label": f"l{i}",
         "decision": "AUTO_PASS", "old_only": False}
        for i in range(3)
    ]
    clustered_res = sampling.select_holdout(clustered)
    assert len(clustered_res["selected_units"]) == 2
    assert clustered_res["unselected_auto_pass"] == 1
    assert clustered_res["shortfall"] == 34


def test_clopper_pearson_upper_matches_design_reference_values():
    assert sampling.clopper_pearson_upper(0, 0) is None
    assert sampling.clopper_pearson_upper(5, 5) == 1.0
    assert np.isclose(sampling.clopper_pearson_upper(0, 24, alpha=0.05), 0.11734, atol=1e-4)
    assert np.isclose(sampling.clopper_pearson_upper(1, 24, alpha=0.05), 0.18281, atol=1e-4)
    assert np.isclose(sampling.clopper_pearson_upper(2, 24, alpha=0.05), 0.23980, atol=1e-4)
    assert np.isclose(sampling.clopper_pearson_upper(0, 18, alpha=0.05), 0.15337, atol=1e-4)
    assert np.isclose(sampling.clopper_pearson_upper(0, 7, alpha=0.05), 0.34816, atol=1e-4)
    # alpha >= 0.5 でも探索下限が0から正しく収束する
    assert sampling.clopper_pearson_upper(5, 10, alpha=0.8) < 0.5


def test_summarize_evaluation_separates_calibration_holdout_and_blocks_identifiers():
    calibration = [
        {"image_number": 1, "stratum": "soil_grass", "decision": "AUTO_PASS",
         "human_verdict": "曖昧"},
        {"image_number": 1, "stratum": "soil_grass", "decision": "AUTO_FAIL_CANDIDATE",
         "human_verdict": "正しい"},
    ]
    holdout = [
        {"image_number": 3, "stratum": "soil_grass", "decision": "AUTO_PASS",
         "human_verdict": "正しい"},
        {"image_number": 4, "stratum": "rock_scree", "decision": "AUTO_FAIL",
         "human_verdict": "正しい"},
    ]
    report = sampling.summarize_evaluation(calibration, holdout)
    assert set(report) == {"calibration", "holdout"}
    # 曖昧へのAUTO_PASSは誤合格に計上、AUTO_FAIL_CANDIDATEはffr_corrに非計上
    assert report["calibration"]["fdr_pass"]["k"] == 1
    assert report["calibration"]["fpr_err"]["k"] == 1
    assert report["calibration"]["ffr_corr"]["k"] == 0
    assert report["holdout"]["fdr_pass"]["k"] == 0
    assert report["holdout"]["ffr_corr"]["k"] == 1
    assert report["holdout"]["auto_pass_unique_images"] == 1

    # 校正とホールドアウトで画像番号が重複すれば拒否
    with pytest.raises(ValueError):
        sampling.summarize_evaluation(calibration, [
            {"image_number": 1, "stratum": "soil_grass", "decision": "AUTO_PASS",
             "human_verdict": "正しい"},
        ])

    for bad_report in (
        {"asset_id": "1234"},
        {"note": "HTTPS://example.com/photo.jpg"},
        {"note": "file:///tmp/photo.png"},
        {"note": "H:/mc-blueprint/raw.png"},
        {"note": r"C:\data\raw.png"},
        {"id": str(uuid4())},
        {str(uuid4()): 1},
        {"items": [Path("raw.png")]},
        {"items": {uuid4()}},
    ):
        with pytest.raises(ValueError):
            sampling.assert_no_identifiers(bad_report)
