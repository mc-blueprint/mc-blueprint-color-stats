import numpy as np
import pytest

from colorstats.analyze import region_policy
from tests.test_region_policy import regional_payload as regional_payload
from tests.test_segment import payload as payload


@pytest.mark.parametrize("label,semantic", [
    ("ground_soil", 13), ("ground_soil", 29), ("ground_soil", 94),
    ("ground_grass", 17), ("ground_grass", 29),
    ("rock_face", 16), ("rock_face", 34), ("rock_scree", 34),
    ("rock_scree", 68), ("snow_ice", 16), ("sand", 13), ("path_natural", 94),
])
def test_coarse_parent_alone_cannot_adopt_fine_ground_role(label, semantic):
    class_map = np.array([[semantic]], dtype=np.uint8)
    rows = [(label, np.ones((1, 1), dtype=bool), 1.0)]
    masks, reasons, metrics = region_policy.constrain(
        class_map, rows, [label], version=region_policy.GROUND_VERSION)
    assert not masks["real_terrain/" + label].any()
    assert reasons["coarse_support"].all()
    assert metrics["effective_pixels"] == 0


def test_specific_support_keeps_grass_sand_and_path_without_score_priority():
    semantic = np.array([[9, 46, 52, 91]], dtype=np.uint8)
    labels = ["ground_soil", "ground_grass", "sand", "path_natural"]
    rows = [(label, np.ones(semantic.shape, dtype=bool), 0.99 if label == "ground_soil"
             else 0.35) for label in labels]
    masks, reasons, metrics = region_policy.constrain(
        semantic, rows, labels, version=region_policy.GROUND_VERSION)
    assert masks["real_terrain/path_natural"].tolist() == [[False, False, True, True]]
    assert masks["real_terrain/ground_grass"].tolist() == [[True, False, False, False]]
    assert masks["real_terrain/sand"].tolist() == [[False, True, False, False]]
    assert metrics["effective_pixels"] == 4
    assert not reasons["conflict"].any()

@pytest.mark.parametrize("version", [region_policy.VERSION, region_policy.GROUND_VERSION])
def test_parent_union_conflict_and_safety_are_preserved(version):
    semantic = np.array([[0, 4, 8, 2, 12]], dtype=np.uint8)
    labels = ["wall_main", "wall_secondary", "tree_trunk", "vegetation_tree_canopy",
              "window_frame", "window_glass"]
    rows = [(label, semantic == 8 if label.startswith("window_")
             else np.ones(semantic.shape, dtype=bool), 0.8) for label in labels]
    masks, reasons, _ = region_policy.constrain(semantic, rows, labels, version=version)
    assert masks["real_building/wall"].tolist() == [[True, False, False, False, False]]
    assert masks["real_terrain/tree"].tolist() == [[False, True, False, False, False]]
    assert reasons["conflict"].tolist() == [[False, False, True, False, False]]
    assert reasons["sky"][0, 3] and reasons["person"][0, 4]
    assert all(not mask[0, 3:].any() for mask in masks.values())


def test_only_ground_support_changes_and_legacy_table_is_unchanged():
    changed = {label for label, values in region_policy.ALLOW.items()
               if values != region_policy.GROUND_TABLE["allow"][label]}
    assert changed == {"ground_soil", "ground_grass", "rock_face", "rock_scree",
                       "sand", "snow_ice", "path_natural"}
    assert region_policy.parent_table_reference()["version"] == "ade-role-parents-v2"
    assert region_policy.parent_table_reference(
        region_policy.GROUND_VERSION)["version"] == "ade-role-parents-v3"
    assert region_policy.policy_hash() != region_policy.policy_hash(region_policy.GROUND_VERSION)
    for label in changed:
        assert set(region_policy.GROUND_TABLE["allow"][label]) <= set(region_policy.ALLOW[label])


def test_unknown_policy_cannot_use_legacy_rules():
    with pytest.raises(ValueError, match="未対応"):
        region_policy.constrain(np.array([[29]]), [], [], version="unknown")


def test_new_method_requires_fixed_prep_and_separate_artifact(regional_payload, monkeypatch):
    import copy
    import uuid
    from pathlib import Path
    from types import SimpleNamespace

    from ops.deploy.m3_analysis import _check_policy_reuse

    from colorstats.analyze import segment, segment_models
    from tests.test_region_policy import make_claim

    payload = regional_payload
    payload.update(method=region_policy.GROUND_METHOD,
                   prompts={"ground_soil": "soil", "ground_grass": "grass"})
    semantic = np.full((6, 8), 29, dtype=np.uint8)
    semantic[:, :4] = 9
    rows = [(label, np.ones(semantic.shape, dtype=bool), 0.8) for label in payload["prompts"]]
    monkeypatch.setattr(segment_models, "predict_regions", lambda *a: (semantic, rows, {}))
    new_hash = segment.config_hash(payload)
    prepared = segment.prepare(make_claim(payload, segment, "segment"))
    for temporary, target in prepared.files:
        temporary.replace(target)
    policy = copy.deepcopy(prepared.data["region_policy"])
    assert policy["version"] == region_policy.GROUND_VERSION
    assert policy["parent_table"] == region_policy.parent_table_reference(
        region_policy.GROUND_VERSION)
    assert policy["metrics"]["excluded_pixels"]["coarse_support"] == 24
    policy["run_id"] = str(uuid.uuid4())
    color_payload = {"input_path": payload["input_path"], "input_sha256": payload["input_sha256"],
                     "region_run_id": policy["run_id"], "region_policy": policy}
    masks = region_policy.load_masks(color_payload)
    assert masks["real_terrain/ground_grass"].sum() == 24
    assert not masks["real_terrain/ground_soil"].any()
    source = SimpleNamespace(parameters=prepared.info.parameters, config_hash=new_hash)
    _check_policy_reuse(source, {"segment": {"method": region_policy.GROUND_METHOD}})
    with pytest.raises(ValueError, match="再利用"):
        _check_policy_reuse(source, {"segment": {"method": region_policy.METHOD}})
    legacy = {**payload, "method": region_policy.METHOD}
    assert segment.config_hash(legacy) != new_hash
    with pytest.raises(ValueError, match="再利用"):
        _check_policy_reuse(SimpleNamespace(
            parameters=segment._configuration(legacy), config_hash=segment.config_hash(legacy)),
            {"segment": {"method": region_policy.GROUND_METHOD}})
    with pytest.raises(ValueError, match="固定prep"):
        segment.config_hash({**payload, "input_run_id": None})
    policy["parent_table"] = region_policy.parent_table_reference()
    with pytest.raises(ValueError, match="hash"):
        region_policy.load_masks(color_payload)
    assert Path(payload["input_path"]).is_file()
