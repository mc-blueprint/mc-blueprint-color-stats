from pathlib import Path

import numpy as np
import pytest

from colorstats.analyze import region_policy
from tests.test_region_policy import regional_payload as regional_payload
from tests.test_segment import payload as payload

V1_HASH_CRLF = "3dad77aa16f42d620dc85cdf2e81586288db93c67154c86a39c68fb1774e65ba"
V1_HASH_LF = "e3d4ddf2d4fcfbcd334c643ae7ee7594a24388130466357d3e27b50c3ec3fde5"
V2_HASH = "60d2db79574623fbd3ed0504cf96b40a555625fa0d22a2f36b5a9923a6079900"
V3_HASH = "beb66f73550cc8ad683a90d6194202ac10cc61410c5e081447cc591967cf2a27"


@pytest.mark.parametrize("version", [region_policy.GROUND_VERSION, region_policy.GROUND_V3_VERSION])
@pytest.mark.parametrize("label,semantic", [
    ("ground_soil", 13), ("ground_soil", 29), ("ground_soil", 94),
    ("ground_grass", 17), ("ground_grass", 29),
    ("rock_face", 16), ("rock_face", 34), ("rock_scree", 34),
    ("rock_scree", 68), ("snow_ice", 16), ("sand", 13), ("path_natural", 94),
])
def test_coarse_parent_alone_cannot_adopt_fine_ground_role(version, label, semantic):
    class_map = np.array([[semantic]], dtype=np.uint8)
    rows = [(label, np.ones((1, 1), dtype=bool), 1.0)]
    masks, reasons, metrics = region_policy.constrain(
        class_map, rows, [label], version=version)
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

@pytest.mark.parametrize("version", [
    region_policy.VERSION, region_policy.GROUND_VERSION, region_policy.GROUND_V3_VERSION,
])
def test_parent_union_conflict_and_safety_are_preserved(version):
    semantic = np.array([[0, 1, 4, 8, 2, 12]], dtype=np.uint8)
    labels = ["wall_main", "wall_secondary", "gable_wall", "tree_trunk",
              "vegetation_tree_canopy", "window_frame", "window_glass"]
    rows = [(label, semantic == 8 if label.startswith("window_")
             else np.ones(semantic.shape, dtype=bool), 0.8) for label in labels]
    masks, reasons, metrics = region_policy.constrain(semantic, rows, labels, version=version)
    assert masks["real_building/wall"].tolist() == [[True, True, False, False, False, False]]
    assert masks["real_terrain/tree"].tolist() == [[False, False, True, False, False, False]]
    assert reasons["conflict"].tolist() == [[False, False, False, True, False, False]]
    assert reasons["sky"][0, 4] and reasons["person"][0, 5]
    assert all(not mask[0, 4:].any() for mask in masks.values())
    assert metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) == (
        metrics["raw_pixels"])
    if version == region_policy.GROUND_V3_VERSION:
        assert metrics["legacy_conflict_retained_pixels"] == 0


def test_only_ground_support_changes_and_legacy_table_is_unchanged():
    changed = {label for label, values in region_policy.ALLOW.items()
               if values != region_policy.GROUND_TABLE["allow"][label]}
    assert changed == {"ground_soil", "ground_grass", "rock_face", "rock_scree",
                       "sand", "snow_ice", "path_natural"}
    assert region_policy.parent_table_reference()["version"] == "ade-role-parents-v2"
    assert region_policy.parent_table_reference(
        region_policy.GROUND_VERSION)["version"] == "ade-role-parents-v3"
    assert region_policy.parent_table_reference(
        region_policy.GROUND_V3_VERSION) == region_policy.parent_table_reference(
        region_policy.GROUND_VERSION)
    classes_bytes = Path(region_policy.__file__).with_name("oneformer-classes.json").read_bytes()
    expected_v1 = V1_HASH_CRLF if b"\r\n" in classes_bytes else V1_HASH_LF
    assert region_policy.policy_hash() == expected_v1
    assert region_policy.policy_hash(region_policy.GROUND_VERSION) == V2_HASH
    assert region_policy.policy_hash(region_policy.GROUND_V3_VERSION) == V3_HASH
    hashes = {
        region_policy.policy_hash(),
        region_policy.policy_hash(region_policy.GROUND_VERSION),
        region_policy.policy_hash(region_policy.GROUND_V3_VERSION),
    }
    assert len(hashes) == 3
    for label in changed:
        assert set(region_policy.GROUND_TABLE["allow"][label]) <= set(region_policy.ALLOW[label])


def test_policy_hash_line_endings_and_legacy_table_binding(tmp_path, monkeypatch):
    raw = Path(region_policy.__file__).with_name("oneformer-classes.json").read_bytes()
    lf = raw.replace(b"\r\n", b"\n")
    crlf = lf.replace(b"\n", b"\r\n")
    fake_module = tmp_path / "region_policy.py"
    classes = tmp_path / "oneformer-classes.json"
    monkeypatch.setattr(region_policy, "__file__", str(fake_module))

    classes.write_bytes(crlf)
    assert region_policy.policy_hash() == V1_HASH_CRLF
    assert region_policy.policy_hash(region_policy.GROUND_VERSION) == V2_HASH
    assert region_policy.policy_hash(region_policy.GROUND_V3_VERSION) == V3_HASH

    classes.write_bytes(lf)
    assert region_policy.policy_hash() == V1_HASH_LF
    assert region_policy.policy_hash(region_policy.GROUND_VERSION) == V2_HASH
    assert region_policy.policy_hash(region_policy.GROUND_V3_VERSION) == V3_HASH

    mutated = {**region_policy.PARENT_TABLE, "version": "ade-role-parents-v2-modified"}
    monkeypatch.setattr(region_policy, "PARENT_TABLE", mutated)
    assert region_policy.policy_hash(region_policy.GROUND_VERSION) == V2_HASH
    assert region_policy.policy_hash(region_policy.GROUND_V3_VERSION) != V3_HASH


def test_v3_retains_legacy_conflict_while_preserving_v2_behavior():
    semantic = np.array([[9, 46, 52, 91, 29]], dtype=np.uint8)
    labels = ["ground_soil", "ground_grass", "sand", "path_natural"]
    scores = {"ground_soil": 0.35, "ground_grass": 0.8, "sand": 0.8, "path_natural": 0.99}
    rows = [(label, np.ones(semantic.shape, dtype=bool), scores[label]) for label in labels]

    v1_masks, v1_reasons, _ = region_policy.constrain(
        semantic, rows, labels, version=region_policy.VERSION)
    v2_masks, v2_reasons, v2_metrics = region_policy.constrain(
        semantic, rows, labels, version=region_policy.GROUND_VERSION)
    v3_masks, v3_reasons, v3_metrics = region_policy.constrain(
        semantic, rows, labels, version=region_policy.GROUND_V3_VERSION)

    assert v1_reasons["conflict"].tolist() == [[False, False, True, True, True]]
    # v2の挙動は不変：画素2・3はpath_naturalへ自動昇格する。
    assert v2_masks["real_terrain/path_natural"].tolist() == [[False, False, True, True, False]]
    assert v2_metrics["effective_pixels"] == 4
    assert not v2_reasons["conflict"].any()
    assert "legacy_conflict_retained_pixels" not in v2_metrics

    # v3はpath_naturalのscoreが高くても画素2・3を旧競合として保留し、非競合の0・1のみ採択する。
    assert v3_masks["real_terrain/ground_grass"].tolist() == [[True, False, False, False, False]]
    assert v3_masks["real_terrain/sand"].tolist() == [[False, True, False, False, False]]
    assert not v3_masks["real_terrain/path_natural"].any()
    assert not v3_masks["real_terrain/ground_soil"].any()
    assert v3_reasons["conflict"].tolist() == [[False, False, True, True, False]]
    assert v3_reasons["coarse_support"].tolist() == [[False, False, False, False, True]]
    assert not (v3_reasons["conflict"] & v3_reasons["coarse_support"]).any()
    assert v3_reasons["void"].tolist() == [[False, False, True, True, True]]
    assert v3_metrics["effective_pixels"] == 2
    assert v3_metrics["excluded_pixels"]["conflict"] == 2
    assert v3_metrics["excluded_pixels"]["coarse_support"] == 1
    assert v3_metrics["legacy_conflict_retained_pixels"] == 2
    assert v3_metrics["effective_pixels"] + sum(v3_metrics["excluded_pixels"].values()) == (
        v3_metrics["raw_pixels"])
    for role in v3_masks:
        assert not (v3_masks[role] & ~v1_masks[role]).any()
    assert set(v3_reasons) == set(v2_reasons)


def test_v3_coarse_only_multi_overlap_stays_coarse_support():
    semantic = np.array([[13]], dtype=np.uint8)
    labels = ["ground_soil", "sand"]
    rows = [(label, np.ones((1, 1), dtype=bool), 0.8) for label in labels]
    masks, reasons, metrics = region_policy.constrain(
        semantic, rows, labels, version=region_policy.GROUND_V3_VERSION)
    assert all(not mask.any() for mask in masks.values())
    assert reasons["coarse_support"].all()
    assert not reasons["conflict"].any()
    assert metrics["legacy_conflict_retained_pixels"] == 0
    assert metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) == (
        metrics["raw_pixels"])


def test_v3_never_promotes_old_conflict_and_only_adopts_old_non_conflict():
    semantic = np.array([[52, 52, 91, 91, 9, 46, 13]], dtype=np.uint8)
    labels = ["ground_soil", "path_natural", "ground_grass", "sand"]
    soil_mask = np.array([[True, False, True, False, False, False, True]], dtype=bool)
    path_mask = np.array([[True, True, True, True, False, False, False]], dtype=bool)
    grass_mask = np.array([[False, False, False, False, True, False, False]], dtype=bool)
    sand_mask = np.array([[False, False, False, False, False, True, False]], dtype=bool)
    rows = [
        ("ground_soil", soil_mask, 0.9),
        ("path_natural", path_mask, 0.4),
        ("ground_grass", grass_mask, 0.5),
        ("sand", sand_mask, 0.5),
    ]

    v1_masks, v1_reasons, _ = region_policy.constrain(
        semantic, rows, labels, version=region_policy.VERSION)
    v3_masks, v3_reasons, v3_metrics = region_policy.constrain(
        semantic, rows, labels, version=region_policy.GROUND_V3_VERSION)

    # 画素0・2は旧競合のためv3で昇格しない。画素1・3は非競合のためv1・v3双方で採択される。
    assert v1_reasons["conflict"].tolist() == [[True, False, True, False, False, False, False]]
    assert v3_masks["real_terrain/path_natural"].tolist() == [
        [False, True, False, True, False, False, False]]
    for role in v3_masks:
        assert not (v3_masks[role] & v1_reasons["conflict"]).any()
        assert not (v3_masks[role] & ~v1_masks[role]).any()
    assert v3_reasons["coarse_support"].tolist() == [
        [False, False, False, False, False, False, True]]
    assert v3_metrics["effective_pixels"] + sum(v3_metrics["excluded_pixels"].values()) == (
        v3_metrics["raw_pixels"])


def test_v3_six_way_exclusive_partition_includes_semantic_mismatch():
    semantic = np.array([[9, 2, 12, 52, 13, 0]], dtype=np.uint8)
    labels = ["ground_grass", "ground_soil", "path_natural"]
    rows = [
        ("ground_grass", np.array([[True, True, True, False, False, True]], dtype=bool), 0.8),
        ("ground_soil", np.array([[False, False, False, True, True, False]], dtype=bool), 0.7),
        ("path_natural", np.array([[False, False, False, True, False, False]], dtype=bool), 0.9),
    ]
    masks, reasons, metrics = region_policy.constrain(
        semantic, rows, labels, version=region_policy.GROUND_V3_VERSION)
    assert masks["real_terrain/ground_grass"].tolist() == [
        [True, False, False, False, False, False]]
    assert reasons["sky"][0, 1] and reasons["person"][0, 2]
    assert reasons["conflict"][0, 3] and reasons["coarse_support"][0, 4]
    assert reasons["semantic_mismatch"][0, 5]
    assert metrics["excluded_pixels"] == {
        "sky": 1, "person": 1, "conflict": 1, "coarse_support": 1, "semantic_mismatch": 1,
    }
    assert metrics["effective_pixels"] == 1
    assert metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) == (
        metrics["raw_pixels"])


def test_unknown_policy_cannot_use_legacy_rules(tmp_path):
    from types import SimpleNamespace

    from ops.deploy.m3_analysis import _check_policy_reuse

    with pytest.raises(ValueError, match="未対応"):
        region_policy.constrain(np.array([[29]]), [], [], version="unknown")
    with pytest.raises(ValueError, match="未対応"):
        region_policy.save_artifacts(
            tmp_path / "out.json", "tok", np.array([[29]], dtype=np.uint8), [], [],
            {"payload": {"method": "unknown-method"}},
        )
    with pytest.raises(ValueError, match="未対応"):
        _check_policy_reuse(
            SimpleNamespace(parameters={}, config_hash=""),
            {"segment": {"method": "unknown-method"}},
        )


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


def test_v3_method_artifact_load_and_reuse_isolation(regional_payload, monkeypatch):
    import copy
    import uuid
    from types import SimpleNamespace

    from ops.deploy.m3_analysis import _check_policy_reuse

    from colorstats.analyze import color, segment, segment_models
    from tests.test_region_policy import make_claim

    payload = regional_payload
    payload.update(method=region_policy.GROUND_V3_METHOD,
                   prompts={"ground_soil": "soil", "path_natural": "dirt path"})
    semantic = np.full((6, 8), 52, dtype=np.uint8)
    soil_mask = np.zeros(semantic.shape, dtype=bool)
    soil_mask[:, :4] = True
    path_mask = np.ones(semantic.shape, dtype=bool)
    rows = [("ground_soil", soil_mask, 0.8), ("path_natural", path_mask, 0.7)]
    monkeypatch.setattr(segment_models, "predict_regions", lambda *a: (semantic, rows, {}))

    v3_hash = segment.config_hash(payload)
    v2_payload = {**payload, "method": region_policy.GROUND_METHOD}
    v1_payload = {**payload, "method": region_policy.METHOD}
    v2_hash = segment.config_hash(v2_payload)
    v1_hash = segment.config_hash(v1_payload)
    assert len({v1_hash, v2_hash, v3_hash}) == 3

    prepared = segment.prepare(make_claim(payload, segment, "segment"))
    for temporary, target in prepared.files:
        temporary.replace(target)
    policy = copy.deepcopy(prepared.data["region_policy"])
    assert policy["version"] == region_policy.GROUND_V3_VERSION
    assert policy["parent_table"] == region_policy.parent_table_reference(
        region_policy.GROUND_V3_VERSION)
    assert policy["metrics"]["excluded_pixels"]["conflict"] == 24
    assert policy["metrics"]["legacy_conflict_retained_pixels"] == 24
    assert policy["metrics"]["effective_pixels"] == 24

    policy["run_id"] = str(uuid.uuid4())
    color_payload = {"input_path": payload["input_path"], "input_sha256": payload["input_sha256"],
                     "region_run_id": policy["run_id"], "region_policy": policy}
    masks = region_policy.load_masks(color_payload)
    assert masks["real_terrain/path_natural"].sum() == 24
    assert not masks["real_terrain/ground_soil"].any()
    observations = color.role_observations(color_payload)
    assert observations["real_terrain/path_natural"]["area"] == 24
    assert observations["real_terrain/ground_soil"]["missing"] is True

    v3_source = SimpleNamespace(parameters=prepared.info.parameters, config_hash=v3_hash)
    _check_policy_reuse(v3_source, {"segment": {"method": region_policy.GROUND_V3_METHOD}})
    for other_method in (region_policy.METHOD, region_policy.GROUND_METHOD):
        with pytest.raises(ValueError, match="再利用"):
            _check_policy_reuse(v3_source, {"segment": {"method": other_method}})
    for prev_payload, prev_hash in ((v1_payload, v1_hash), (v2_payload, v2_hash)):
        prev_source = SimpleNamespace(
            parameters=segment._configuration(prev_payload), config_hash=prev_hash)
        with pytest.raises(ValueError, match="再利用"):
            _check_policy_reuse(
                prev_source, {"segment": {"method": region_policy.GROUND_V3_METHOD}})

    for field, tampered in (
        ("parent_table", region_policy.parent_table_reference()),
        ("policy_hash", "0" * 64),
        ("version", region_policy.GROUND_VERSION),
    ):
        broken = copy.deepcopy(color_payload)
        broken["region_policy"][field] = tampered
        with pytest.raises(ValueError, match="hash"):
            region_policy.load_masks(broken)
