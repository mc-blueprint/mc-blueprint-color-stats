"""Issue #181: region_policy v4 5版・segment C3モデル識別・m3_analysis再利用/単独実行のテスト。"""

import copy
import json
import os
import shutil
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from ops.deploy import m3_analysis
from ops.deploy.m3_analysis import _check_policy_reuse, _model_paths, _validate_stages
from sqlalchemy import select
from sqlalchemy.orm import Session

from colorstats.analyze import region_policy, segment, segment_models, visible_wall
from colorstats.schema.models import Job, ProcessingRun
from tests.test_ground_evidence import V1_HASH_CRLF, V1_HASH_LF, V2_HASH, V3_HASH
from tests.test_queue import asset as asset
from tests.test_queue import database as database
from tests.test_queue import queue as queue
from tests.test_region_policy import make_claim
from tests.test_region_policy import regional_payload as regional_payload
from tests.test_segment import payload as payload

VISIBLE_WALL_HASH = "6a3ee354dc9c8be3dab33e7cee5219528166704a1bd66f5d045fbc3c6aa80ab1"


def test_v1_v2_v3_visible_wall_hashes_unchanged_and_v4_hashes_distinct(tmp_path, monkeypatch):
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
    v4_crlf = {v: region_policy.policy_hash(v) for v in region_policy.V4_VERSIONS}

    classes.write_bytes(lf)
    assert region_policy.policy_hash() == V1_HASH_LF
    assert region_policy.policy_hash(region_policy.GROUND_VERSION) == V2_HASH
    assert region_policy.policy_hash(region_policy.GROUND_V3_VERSION) == V3_HASH
    v4_lf = {v: region_policy.policy_hash(v) for v in region_policy.V4_VERSIONS}

    assert v4_crlf == v4_lf
    all_hashes = [V1_HASH_CRLF, V1_HASH_LF, V2_HASH, V3_HASH, *v4_lf.values()]
    assert len(set(all_hashes)) == len(all_hashes)
    assert visible_wall.policy_hash() == VISIBLE_WALL_HASH


def test_v4_parent_tables_only_change_rock_entries():
    v3_allow = region_policy.GROUND_TABLE["allow"]
    face_allow = region_policy.V4_FACE_TABLE["allow"]
    both_allow = region_policy.V4_BOTH_TABLE["allow"]

    assert {k for k in v3_allow if v3_allow[k] != face_allow[k]} == {"rock_face"}
    assert face_allow["rock_face"] == [34]
    assert face_allow["rock_scree"] == []
    assert face_allow["ground_soil"] == []
    assert face_allow["snow_ice"] == []

    assert {k for k in v3_allow if v3_allow[k] != both_allow[k]} == {"rock_face", "rock_scree"}
    assert both_allow["rock_face"] == [34]
    assert both_allow["rock_scree"] == [34]
    assert both_allow["ground_soil"] == []
    assert both_allow["snow_ice"] == []


def test_v4_tree_rescue_non_conflict_building_overlap_and_safety():
    # 画素0: 16(mountain)上でcanopy+trunk重複（同親なので救済）
    # 画素1: 68(hill)上でcanopy単独（救済）
    # 画素2: 16上でcanopy+rock_face重複（非救済→coarse_support）
    # 画素3: 16上でcanopy+ground_grass重複（非救済→semantic_mismatch）
    # 画素4: 16上でcanopy+wall_main(建物role)重複（other_non_tree_rawにより非救済）
    # 画素5: 17(plant)上でcanopy単独（非救済→semantic_mismatch）
    # 画素6: 2(sky), 画素7: 12(person)（安全条件で除外）
    semantic = np.array([[16, 68, 16, 16, 16, 17, 2, 12]], dtype=np.uint8)
    labels = ["vegetation_tree_canopy", "tree_trunk", "rock_face", "ground_grass", "wall_main"]
    rows = [
        ("vegetation_tree_canopy", np.ones((1, 8), dtype=bool), 0.8),
        ("tree_trunk", np.array([[True, False, False, False, False, False, False, False]]), 0.7),
        ("rock_face", np.array([[False, False, True, False, False, False, False, False]]), 0.6),
        ("ground_grass", np.array([[False, False, False, True, False, False, False, False]]), 0.6),
        ("wall_main", np.array([[False, False, False, False, True, False, False, False]]), 0.6),
    ]

    # v3 および v4-rock-* では mountain/hill 上の tree 救済なし
    for no_rescue_ver in (
        region_policy.GROUND_V3_VERSION,
        region_policy.V4_ROCK_FACE_VERSION,
        region_policy.V4_ROCK_BOTH_VERSION,
    ):
        m_nr, _, _ = region_policy.constrain(semantic, rows, labels, version=no_rescue_ver)
        assert not m_nr["real_terrain/tree"].any()

    for version in region_policy.V4_TREE_RESCUE_VERSIONS:
        masks, reasons, metrics = region_policy.constrain(
            semantic, rows, labels, version=version
        )
        assert masks["real_terrain/tree"].tolist() == [
            [True, True, False, False, False, False, False, False]
        ]
        assert not masks["real_terrain/rock_face"].any()
        assert not masks["real_building/wall"].any()
        assert reasons["sky"][0, 6] and reasons["person"][0, 7]
        assert reasons["coarse_support"].tolist() == [
            [False, False, True, False, False, False, False, False]
        ]
        assert reasons["semantic_mismatch"].tolist() == [
            [False, False, False, True, True, True, False, False]
        ]
        assert not reasons["conflict"].any()
        assert metrics["legacy_conflict_retained_pixels"] == 0
        assert metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) == (
            metrics["raw_pixels"]
        )


def test_v4_rock_34_adoption_conflict_retention_and_v4_tree_keeps_rock_empty():
    semantic = np.array([[34, 34, 34, 16, 68]], dtype=np.uint8)
    labels = ["rock_face", "rock_scree"]
    rows = [
        ("rock_face", np.array([[True, False, True, True, False]], dtype=bool), 0.9),
        ("rock_scree", np.array([[False, True, True, False, True]], dtype=bool), 0.8),
    ]

    # v4-tree では rock_face / rock_scree は空支持のまま
    m_tree, r_tree, _ = region_policy.constrain(
        semantic, rows, labels, version=region_policy.V4_TREE_VERSION
    )
    assert not m_tree["real_terrain/rock_face"].any()
    assert not m_tree["real_terrain/rock_scree"].any()
    assert r_tree["coarse_support"].all()

    for version in (region_policy.V4_ROCK_FACE_VERSION, region_policy.V4_FULL_FACE_VERSION):
        masks, reasons, metrics = region_policy.constrain(semantic, rows, labels, version=version)
        assert masks["real_terrain/rock_face"].tolist() == [[True, False, False, False, False]]
        assert not masks["real_terrain/rock_scree"].any()
        assert reasons["conflict"].tolist() == [[False, False, True, False, False]]
        assert metrics["legacy_conflict_retained_pixels"] == 1
        assert reasons["coarse_support"].tolist() == [[False, True, False, True, True]]
        assert metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) == (
            metrics["raw_pixels"]
        )

    for version in (region_policy.V4_ROCK_BOTH_VERSION, region_policy.V4_FULL_BOTH_VERSION):
        masks, reasons, metrics = region_policy.constrain(semantic, rows, labels, version=version)
        assert masks["real_terrain/rock_face"].tolist() == [[True, False, False, False, False]]
        assert masks["real_terrain/rock_scree"].tolist() == [[False, True, False, False, False]]
        assert reasons["conflict"].tolist() == [[False, False, True, False, False]]
        assert metrics["legacy_conflict_retained_pixels"] == 0
        assert reasons["coarse_support"].tolist() == [[False, False, False, True, True]]
        assert metrics["effective_pixels"] + sum(metrics["excluded_pixels"].values()) == (
            metrics["raw_pixels"]
        )


def test_v4_save_and_load_masks_roundtrip(regional_payload, monkeypatch):
    payload = regional_payload
    payload.update(
        method=region_policy.V4_FULL_BOTH_METHOD,
        prompts={"vegetation_tree_canopy": "trees", "rock_face": "rock cliff"},
    )
    semantic = np.full((6, 8), 16, dtype=np.uint8)
    semantic[:, 4:] = 34
    tree_mask = np.zeros(semantic.shape, dtype=bool)
    tree_mask[:, :4] = True
    rock_mask = np.zeros(semantic.shape, dtype=bool)
    rock_mask[:, 4:] = True
    rows = [("vegetation_tree_canopy", tree_mask, 0.8), ("rock_face", rock_mask, 0.7)]
    monkeypatch.setattr(segment_models, "predict_regions", lambda *a: (semantic, rows, {}))

    prepared = segment.prepare(make_claim(payload, segment, "segment"))
    for temporary, target in prepared.files:
        temporary.replace(target)
    policy = copy.deepcopy(prepared.data["region_policy"])
    assert policy["version"] == region_policy.V4_FULL_BOTH_VERSION
    policy["run_id"] = str(uuid.uuid4())
    color_payload = {
        "input_path": payload["input_path"],
        "input_sha256": payload["input_sha256"],
        "region_run_id": policy["run_id"],
        "region_policy": policy,
    }
    masks = region_policy.load_masks(color_payload)
    assert masks["real_terrain/tree"].sum() == 24
    assert masks["real_terrain/rock_face"].sum() == 24


def test_segment_source_json_validation_and_tiny_config_hash_invariance(regional_payload):
    payload = copy.deepcopy(regional_payload)
    dino_dir = Path(payload["model_paths"]["dino"])
    sam2_dir = Path(payload["model_paths"]["sam2"])

    params_no_src = segment._configuration(payload)
    assert params_no_src["models"]["dino"]["repository"] == segment_models.REPOSITORIES["dino"]
    assert params_no_src["models"]["sam2"]["repository"] == segment_models.REPOSITORIES["sam2"]

    (dino_dir / "source.json").write_text(
        json.dumps({"repository": segment_models.REPOSITORIES["dino"], "license_class": "open"}),
        encoding="utf-8",
    )
    (sam2_dir / "source.json").write_text(
        json.dumps({"repository": segment_models.REPOSITORIES["sam2"], "license_class": "open"}),
        encoding="utf-8",
    )
    tiny_hash = segment.config_hash(payload)
    tiny_params = segment._configuration(payload)
    assert tiny_params["models"]["dino"]["repository"] == "IDEA-Research/grounding-dino-tiny"
    assert tiny_params["models"]["sam2"]["repository"] == "facebook/sam2.1-hiera-tiny"

    (dino_dir / "source.json").write_text(
        json.dumps({"repository": "IDEA-Research/grounding-dino-base", "license_class": "open"}),
        encoding="utf-8",
    )
    base_params = segment._configuration(payload)
    assert base_params["models"]["dino"]["repository"] == "IDEA-Research/grounding-dino-base"
    assert segment.config_hash(payload) != tiny_hash

    for bad_content in (
        "{invalid-json",
        json.dumps(["not-a-dict"]),
        json.dumps({"repository": "IDEA-Research/grounding-dino-base",
                    "license_class": "noncommercial"}),
        json.dumps({"repository": "unknown/model", "license_class": "open"}),
        json.dumps({"license_class": "open"}),
    ):
        (dino_dir / "source.json").write_text(bad_content, encoding="utf-8")
        with pytest.raises(ValueError):
            segment._configuration(payload)


def test_m3_analysis_model_subdirs_reuse_models_arg_and_validate_stages(regional_payload, tmp_path):
    models_root = tmp_path / "models"
    for name in ("sam2", "dino", "oneformer", "sam2-base-plus", "dino-base"):
        (models_root / name).mkdir(parents=True)

    paths = _model_paths(
        models_root,
        ("sam2", "dino", "oneformer"),
        {"model_subdirs": {"sam2": "sam2-base-plus", "dino": "dino-base"}},
    )
    assert Path(paths["sam2"]).name == "sam2-base-plus"
    assert Path(paths["dino"]).name == "dino-base"
    assert Path(paths["oneformer"]).name == "oneformer"

    for bad_subdir in ("../escape", "a/b", "a\\b", "..", "."):
        with pytest.raises(ValueError):
            _model_paths(models_root, ("dino",), {"model_subdirs": {"dino": bad_subdir}})

    assert _validate_stages(("segment",)) == ("segment",)
    assert _validate_stages(("segment", "shade", "color")) == ("segment", "shade", "color")
    for bad_stages in ((), ("unknown",), ("color", "segment"), ("segment", "segment")):
        with pytest.raises(ValueError):
            _validate_stages(bad_stages)

    payload = copy.deepcopy(regional_payload)
    payload["method"] = region_policy.V4_FULL_BOTH_METHOD
    dino_dir = Path(payload["model_paths"]["dino"])
    (dino_dir / "source.json").write_text(
        json.dumps({"repository": "IDEA-Research/grounding-dino-tiny", "license_class": "open"}),
        encoding="utf-8",
    )
    params = segment._configuration(payload)
    source = SimpleNamespace(parameters=params, config_hash=segment.config_hash(payload))
    actual_models_root = dino_dir.parent

    # models 引数あり：一致時は通過、別ルートは拒否
    _check_policy_reuse(
        source,
        {"segment": {"method": region_policy.V4_FULL_BOTH_METHOD}},
        models=actual_models_root,
    )
    with pytest.raises(ValueError, match="再利用"):
        _check_policy_reuse(
            source,
            {"segment": {"method": region_policy.V4_FULL_BOTH_METHOD}},
            models=models_root,
        )
    # model_subdirs が dino-base を指す場合は拒否
    with pytest.raises(ValueError, match="再利用"):
        _check_policy_reuse(
            source,
            {
                "segment": {
                    "method": region_policy.V4_FULL_BOTH_METHOD,
                    "model_subdirs": {"dino": "dino-base", "sam2": "sam2-base-plus"},
                }
            },
        )
    # source.json の repository が改ざんされていた場合は拒否
    tampered = copy.deepcopy(params)
    tampered["models"]["dino"]["repository"] = "IDEA-Research/grounding-dino-base"
    with pytest.raises(ValueError, match="再利用"):
        _check_policy_reuse(
            SimpleNamespace(parameters=tampered, config_hash=source.config_hash),
            {"segment": {"method": region_policy.V4_FULL_BOTH_METHOD}},
        )
    assert "src/colorstats/analyze/region-parents-v4-face.json" in {
        k.replace("\\", "/") for k in m3_analysis.implementation()
    }


@pytest.mark.skipif(
    os.name != "posix" or not os.environ.get("TEST_DATABASE_URL"),
    reason="Linux・隔離PostgreSQL専用",
)
def test_m3_analysis_segment_only_never_runs_shade_or_color_and_strips_model_subdirs(
    queue, asset, regional_payload, tmp_path, monkeypatch
):
    root = tmp_path / "batch_seg_only"
    root.mkdir()
    (root / "outputs").mkdir()
    image = Path(regional_payload["input_path"])
    prep_id = queue.enqueue("prep", asset, "a" * 64, {})
    prep_claim = queue.claim(("prep",), job_ids=[prep_id])
    temporary = image.with_name(".prep")
    temporary.write_bytes(image.read_bytes())
    from colorstats.queue.core import RunInfo

    prep_run = queue.complete(
        prep_claim,
        RunInfo("open", "test", "0.1.0", "test", {}),
        lambda *args: None,
        [(temporary, image)],
    )
    with Session(queue.engine) as session:
        path = session.get(ProcessingRun, prep_run).output_paths[str(image)]

    # base サブディレクトリ配置で model_subdirs 解決と payload 非転記を検証
    models = tmp_path / "models_c3"
    models.mkdir()
    shutil.copytree(regional_payload["model_paths"]["dino"], models / "dino-base")
    shutil.copytree(regional_payload["model_paths"]["sam2"], models / "sam2-base-plus")
    shutil.copytree(regional_payload["model_paths"]["oneformer"], models / "oneformer")
    (models / "dino-base" / "source.json").write_text(
        json.dumps({"repository": "IDEA-Research/grounding-dino-base", "license_class": "open"}),
        encoding="utf-8",
    )
    (models / "sam2-base-plus" / "source.json").write_text(
        json.dumps({"repository": "facebook/sam2.1-hiera-base-plus", "license_class": "open"}),
        encoding="utf-8",
    )

    row = {
        "asset_id": str(asset),
        "sha256": "a" * 64,
        "prep_status": "succeeded",
        "license_class": "open",
        "taxonomy_version": "0.1.0",
        "input_run_id": str(prep_run),
        "input_path": path,
        "input_sha256": segment._hash(path),
        "input_bytes": Path(path).stat().st_size,
    }
    # shade / color 設定を意図的に持たない segment 単独マニフェスト
    manifest = {
        "assets": [row],
        "settings": {
            "stages": ["segment"],
            "segment": {
                "method": region_policy.V4_FULL_BOTH_METHOD,
                "prompts": {"vegetation_tree_canopy": "trees", "rock_face": "bare rock cliff face"},
                "model_subdirs": {
                    "dino": "dino-base",
                    "sam2": "sam2-base-plus",
                    "oneformer": "oneformer",
                },
            },
        },
        "implementation": m3_analysis.implementation(),
    }
    m3_analysis.save(root / "manifest.json", manifest)
    monkeypatch.setattr(m3_analysis, "Sampler", lambda path: nullcontext())
    semantic = np.full((6, 8), 16, dtype=np.uint8)
    monkeypatch.setattr(
        segment_models,
        "predict_regions",
        lambda img, pl, params: (
            semantic,
            [("vegetation_tree_canopy", np.ones((6, 8), dtype=bool), 0.9)],
            {"batch_size": 1},
        ),
    )

    seen_stages = []

    def execute(worker, claim):
        seen_stages.append(claim.stage)
        prepared = segment.prepare(claim)
        worker.queue.complete(
            claim,
            prepared.info,
            lambda s, r: segment.register(s, r, prepared.data),
            prepared.files,
        )

    monkeypatch.setattr(m3_analysis.Worker, "_run_claim", execute)
    m3_analysis.run_batch(queue.engine, root, manifest, models, None, stages=("segment",))

    assert seen_stages == ["segment"]
    with Session(queue.engine) as session:
        jobs = session.scalars(select(Job).where(Job.stage.in_(m3_analysis.STAGES))).all()
        assert len(jobs) == 1
        assert jobs[0].stage == "segment"
        assert "model_subdirs" not in jobs[0].payload
        assert Path(jobs[0].payload["model_paths"]["dino"]).name == "dino-base"
        assert Path(jobs[0].payload["model_paths"]["sam2"]).name == "sam2-base-plus"

    rep = m3_analysis.report(
        queue.engine, root, manifest, root / "seg-report.json", stages=("segment",)
    )
    assert rep["completed_assets"] == 1
    assert not rep["violations"]
    assert list(rep["stages"]) == ["segment"]
