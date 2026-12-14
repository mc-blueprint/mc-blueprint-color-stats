"""Issue #183 検証ランナーの単体テスト（オフライン・合成データ）。"""


import numpy as np
import pytest
from bench.issue183 import runner


def test_parse_human_review_handles_fullwidth_brackets_and_default_correct():
    text = (
        "書いてない物は正しい\n\n"
        "<1/raw/ground_grass/3>: 誤り ; 畑\n"
        "＜2/raw/ground_soil/3>: 誤り ; 土の地面はない\n"
        "<2/old/tree/0>: 曖昧 ; 遠景\n"
    )
    keys = [
        "1/raw/ground_grass/3",
        "1/old/tree/0",
        "2/raw/ground_soil/3",
        "2/old/tree/0",
    ]
    parsed = runner.parse_human_review(text, keys)
    assert parsed == {
        "1/raw/ground_grass/3": "誤り",
        "1/old/tree/0": "正しい",
        "2/raw/ground_soil/3": "誤り",
        "2/old/tree/0": "曖昧",
    }

    with pytest.raises(ValueError):
        runner.parse_human_review("<99/old/tree/0>: 誤り", keys)


def test_build_html_map_and_blind_holdout_text():
    number_map = {
        "files": [
            {"file": "review-01.html", "first": 1, "last": 1},
            {"file": "review-05.html", "first": 5, "last": 6},
        ]
    }
    html_map = runner.build_html_map(number_map)
    assert html_map == {1: "review-01.html", 5: "review-05.html", 6: "review-05.html"}

    holdout = {
        "blind_items": [
            {"canonical_key": "5/old/ground_grass/0", "image_number": 5, "label": "ground_grass"},
            {"canonical_key": "6/new/tree/0", "image_number": 6, "label": "tree"},
        ]
    }
    text = runner.format_holdout_blind_text(holdout, html_map)
    assert "5/old/ground_grass/0\treview-05.html" in text
    assert "6/new/tree/0\treview-05.html" in text
    assert "AUTO_PASS" not in text
    assert "AUTO_FAIL" not in text
    assert "HUMAN_REVIEW" not in text


def test_select_synthetic_seeds_is_deterministic_and_balanced():
    calib_correct = [
        {
            "key": "1/old/tree/0",
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "tree",
        },
    ]
    strata = ("soil_grass", "rock_scree", "soil_path_sand", "wooded_mountain", "snow")
    remaining = [
        {
            "canonical_key": f"{10 + i}/old/ground_grass/0",
            "image_number": 10 + i,
            "stratum": strata[i % 5],
            "stage_group": "final_role",
            "label": "ground_grass",
            "area_ratio": 0.1,
        }
        for i in range(25)
    ]
    seeds1 = runner.select_synthetic_seeds(calib_correct, remaining, extra_count=10)
    seeds2 = runner.select_synthetic_seeds(calib_correct, remaining, extra_count=10)
    assert seeds1 == seeds2
    assert len(seeds1) == 11
    assert seeds1[0]["seed_source"] == "calibration_correct"
    extra_strata = [s["stratum"] for s in seeds1[1:]]
    for s in strata:
        assert extra_strata.count(s) == 2


def test_generate_synthetic_cases_creates_destructive_and_control():
    mask = np.zeros((100, 120), dtype=bool)
    mask[30:70, 30:70] = True
    donor = np.zeros((100, 120), dtype=bool)
    donor[5:25, 5:25] = True

    seeds = [
        {
            "key": "1/old/tree/0",
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "tree",
            "seed_source": "calibration_correct",
        },
        {
            "key": "1/semantic/4/0",
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "semantic",
            "label": "4",
            "seed_source": "calibration_correct",
        },
    ]
    cases, _skipped = runner.generate_synthetic_cases(
        seeds, lambda _s: mask, lambda _s: donor
    )
    ops_tree = {c["operator"] for c in cases if c["base_key"] == "1/old/tree/0"}
    assert {"label_swap_near", "label_swap_far", "mask_transplant", "severe_dilation",
            "partial_crop", "boundary_shift", "micro_perturbation"} <= ops_tree
    ops_sem = {c["operator"] for c in cases if c["base_key"] == "1/semantic/4/0"}
    assert "label_swap_near" not in ops_sem
    assert {"mask_transplant", "severe_dilation", "partial_crop", "boundary_shift"} <= ops_sem


def test_evaluate_phase1_triggers_cut_at_two_false_passes():
    def make_log(verdict, conf="high", sem="correct", prob=0.99):
        return {
            "ok": True,
            "area_ratio": 0.1,
            "verdict_prob": prob,
            "response": {
                "observed_content": "test",
                "semantic_consistency": sem,
                "over_detection": "none",
                "under_detection": "none",
                "boundary_accuracy": "accurate",
                "verdict": verdict,
                "confidence": conf,
                "reason_ja": "テスト",
            },
        }

    calib_meta = [
        {"key": "1/old/ground_grass/0", "image_number": 1, "stratum": "soil_grass",
         "stage": "old", "label": "ground_grass", "human_verdict": "誤り"},
        {"key": "1/old/ground_soil/0", "image_number": 1, "stratum": "soil_grass",
         "stage": "old", "label": "ground_soil", "human_verdict": "誤り"},
        {"key": "1/old/tree/0", "image_number": 1, "stratum": "soil_grass",
         "stage": "old", "label": "tree", "human_verdict": "正しい"},
    ]
    logs_a = {m["key"]: make_log("correct") for m in calib_meta}
    logs_b = {m["key"]: make_log("correct") for m in calib_meta}
    res = runner.evaluate_phase1(calib_meta, [], logs_a, logs_b)
    assert res["cut_triggered"] is True
    assert res["calibration_all"]["fpr_err"]["k"] == 2
    assert res["calibration_all"]["fpr_err"]["n"] == 2


def test_frozen_prompt_spec_hash_is_stable():
    s1 = runner.frozen_prompt_spec(high_prob_threshold=0.90, models={"a": "x"}, prompt_version="v1")
    s2 = runner.frozen_prompt_spec(high_prob_threshold=0.90, models={"a": "x"}, prompt_version="v1")
    assert s1["config_hash"] == s2["config_hash"]
    s3 = runner.frozen_prompt_spec(high_prob_threshold=0.95, models={"a": "x"}, prompt_version="v1")
    assert s1["config_hash"] != s3["config_hash"]
    s4 = runner.frozen_prompt_spec(high_prob_threshold=0.90, models={"a": "x"}, prompt_version="v2")
    assert s1["config_hash"] != s4["config_hash"]
    prompt_v2 = runner.build_prompt_for_version(
        "ground_grass", stage="old", area_ratio=0.25, connected_components=2, prompt_version="v2"
    )
    assert all(p in prompt_v2 for p in ("Panel A", "Panel B", "Panel C", "Panel D"))
    assert "over_detection" in prompt_v2 and "severe" in prompt_v2 and "inaccurate" in prompt_v2
    assert "old" not in prompt_v2.lower() and "new" not in prompt_v2.lower()

