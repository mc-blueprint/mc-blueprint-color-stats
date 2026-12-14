import base64
import copy
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from bench.issue180 import review
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from colorstats import retention
from colorstats.analyze import prep, region_policy, segment, segment_models
from colorstats.schema.models import Asset, Job, ProcessingRun, ProcessingRunInput, Retention
from tests.test_queue import asset as asset
from tests.test_queue import database as database
from tests.test_queue import queue as queue
from tests.test_region_policy import regional_payload as regional_payload
from tests.test_segment import payload as payload
from tests.test_segment_db import prep_source as prep_source


@pytest.mark.parametrize("orientation", range(2, 9))
def test_exif_original_keeps_bytes_and_prep_mask_coordinates(tmp_path, orientation):
    pixels = np.zeros((6, 8, 3), dtype=np.uint8)
    pixels[:, :3, 0] = 255
    pixels[:, 3:, 2] = 255
    image = Image.fromarray(pixels)
    exif = image.getexif()
    exif[274] = orientation
    raw_path = tmp_path / "original.jpg"
    image.save(raw_path, quality=100, subsampling=0, exif=exif)
    raw = raw_path.read_bytes()
    with Image.open(io.BytesIO(raw)) as original:
        expected = np.array(original.convert("RGB"))
    prepared = prep._inspect(raw_path)["resized"]
    np.testing.assert_array_equal(np.array(prepared), expected)
    stream = io.BytesIO()
    prepared.save(stream, format="JPEG", quality=90, optimize=True)
    photo = review._uri(stream.getvalue())
    source = review._uri(raw)
    assert base64.b64decode(source.split(",", 1)[1]) == raw
    with Image.open(io.BytesIO(base64.b64decode(photo.split(",", 1)[1]))) as background:
        assert background.size == (8, 6)
        assert background.getexif().get(274, 1) == 1
        assert np.array(background)[:, :2, 0].mean() > np.array(background)[:, :2, 2].mean()
    mask = expected[:, :, 0] > expected[:, :, 2]
    uri = review.mobile.mask_uri(mask, prepared.size)
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as shown:
        assert shown.size == prepared.size
        np.testing.assert_array_equal(np.array(shown) != 0, mask)


@pytest.fixture
def presentation(queue, asset, regional_payload, prep_source, tmp_path, monkeypatch, request):
    payload = regional_payload
    raw = tmp_path / "raw.png"
    raw.write_bytes(Path(payload["input_path"]).read_bytes())
    if orientation := getattr(request, "param", None):
        with Image.open(raw) as original:
            exif = original.getexif()
            exif[274] = orientation
            raw = tmp_path / "raw.jpg"
            original.convert("RGB").save(raw, exif=exif)
    with Session(queue.engine) as session, session.begin():
        original = session.get(Asset, asset)
        original.storage_path = str(raw)
        original.sha256 = segment._hash(raw)
        original.width, original.height = 8, 6
        original.quality = {"metadata": {"issue180_evaluation": {
            "seed": 20261201, "sample_count": 1, "candidate_count": 1,
            "selection_sha256": "c" * 64,
            "plan_sha256": "a" * 64, "code_commit": "b" * 40,
            "number": 1, "stratum": "soil_grass"}}}
        retention.register_asset(session, original, {}, "fixture")
        retention.register_file(session, asset, "fixture", payload["input_path"], "derived")

    def predict(*args):
        semantic = np.full((6, 8), 29, dtype=np.uint8)
        semantic[:, :4] = 9
        return semantic, [(label, np.ones((6, 8), dtype=bool), 0.8)
                          for label in payload["prompts"]], {}

    payload["prompts"] = {"ground_grass": "grass", "ground_soil": "soil"}
    payload["host"] = "fixture"
    monkeypatch.setattr(segment_models, "predict_regions", predict)
    ids = []
    for method in (region_policy.METHOD, region_policy.GROUND_METHOD):
        current = {**payload, "method": method,
                   "output_path": str(tmp_path / f"{method}.json")}
        queue.enqueue("segment", asset, segment.config_hash(current), current)
        claim = queue.claim(("segment",))
        result = segment.prepare(claim)
        ids.append(queue.complete(claim, result.info,
                                 lambda s, run, data=result.data: segment.register(s, run, data),
                                 result.files))
    manifest = {"format": review.TEMPLATE, "seed": 20261201, "plan_sha256": "a" * 64,
                "candidate_count": 1, "sample_count": 1, "selection_sha256": "c" * 64,
                "code_commit": "b" * 40, "samples": [{
                    "number": 1, "stratum": "soil_grass", "asset_id": str(asset),
                    "raw_sha256": segment._hash(raw), "prep_run_id": str(prep_source),
                    "old_run_id": str(ids[0]), "new_run_id": str(ids[1])}]}
    path = tmp_path / "manifest.json"
    path.write_bytes(review._json(manifest))
    output = tmp_path / "presentation"
    mapping = review.build(queue.engine, path, segment._hash(path), output, host="fixture")
    return output, mapping, manifest


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="隔離DB専用")
@pytest.mark.parametrize("presentation", [6, 8], indirect=True)
def test_exif_presentation_uses_prep_background_and_preserves_original(queue, presentation):
    directory, mapping, manifest = presentation
    assert review.validate_delivery(queue.engine, directory,
                                    mapping["presentation_run_id"]) == mapping
    with Session(queue.engine) as session:
        sample = manifest["samples"][0]
        asset = session.get(Asset, sample["asset_id"])
        old = session.get(ProcessingRun, sample["old_run_id"])
        original = review._uri(Path(asset.storage_path).read_bytes())
        photo = review._uri(Path(old.parameters["payload"]["input_path"]).read_bytes())
    content = (directory / mapping["files"][0]["file"]).read_text("utf-8")
    assert review.image_tag(original, "原画像", "raw") in content
    assert f"--photo:url('{photo}')" in content
    assert original != photo


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="隔離DB専用")
def test_presentation_is_deterministic_and_reply_does_not_change_acceptance(
    queue, asset, presentation, tmp_path,
):
    directory, mapping, manifest = presentation
    assert review.validate_delivery(queue.engine, directory,
                                    mapping["presentation_run_id"]) == mapping
    assert mapping["image_count"] == 1 and mapping["keys"]
    with Session(queue.engine) as session:
        before = copy.deepcopy(session.get(Asset, asset).quality)
        run = session.get(ProcessingRun, mapping["presentation_run_id"])
        assert session.scalar(select(func.count()).select_from(ProcessingRunInput).where(
            ProcessingRunInput.run_id == run.id)) == 3
        cards1 = review._render(session, manifest, "fixture")[0]
        cards2 = review._render(session, manifest, "fixture")[0]
        assert cards1 == cards2
    text = "全画像・全提示領域確認済み\n" + "\n".join(
        f"{key}: 曖昧；合成" for key in mapping["keys"])
    rid = review.record_reply(queue.engine, directory, mapping["presentation_run_id"],
                              text, tmp_path / "answers.json")
    with Session(queue.engine) as session:
        result = session.get(ProcessingRun, rid)
        assert result.parameters["presentation_run_id"] == mapping["presentation_run_id"]
        assert session.get(ProcessingRunInput, (rid, run.id)) is not None
        assert session.get(Asset, asset).quality == before


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="隔離DB専用")
@pytest.mark.parametrize("tamper", ["html", "mapping", "manifest", "raw", "expiry"])
def test_delivery_rejects_changed_files_and_expiry(queue, asset, presentation, tamper):
    directory, mapping, _ = presentation
    if tamper == "expiry":
        with Session(queue.engine) as session, session.begin():
            session.scalar(select(Retention).where(Retention.asset_id == asset)).expires_at = (
                datetime.now(UTC) - timedelta(seconds=1))
    elif tamper == "raw":
        with Session(queue.engine) as session:
            Path(session.get(Asset, asset).storage_path).write_bytes(b"modified")
    else:
        name = {"html": mapping["files"][0]["file"], "mapping": "number-map.json",
                "manifest": "evaluation-manifest.json"}[tamper]
        path = directory / name
        path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises((ValueError, PermissionError)):
        review.validate_delivery(queue.engine, directory, mapping["presentation_run_id"])


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="隔離DB専用")
@pytest.mark.parametrize("field", ["seed", "candidate_count", "plan_sha256",
                                  "selection_sha256", "stratum"])
def test_manifest_cannot_replace_acquisition_facts(queue, presentation, tmp_path, field):
    _, _, manifest = presentation
    if field == "stratum":
        manifest["samples"][0][field] = "snow"
    else:
        manifest[field] = 2 if field in {"seed", "candidate_count"} else "d" * 64
    path = tmp_path / "forged-manifest.json"
    path.write_bytes(review._json(manifest))
    with pytest.raises(ValueError, match="DB固定"):
        review.build(queue.engine, path, segment._hash(path), tmp_path / "forged", host="fixture")


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="隔離DB専用")
def test_modifying_html_and_number_map_together_cannot_replace_db(queue, presentation):
    directory, mapping, _ = presentation
    page = directory / mapping["files"][0]["file"]
    page.write_bytes(page.read_bytes().replace(b"<article", b"<article hidden", 1))
    mapping["files"][0]["sha256"] = segment._hash(page)
    (directory / "number-map.json").write_text(json.dumps(mapping), encoding="utf-8")
    with pytest.raises(ValueError, match="DB固定SHA"):
        review.validate_delivery(queue.engine, directory, mapping["presentation_run_id"])


@pytest.mark.parametrize("suffix", ["", "1/raw/grass/0: 正しい\n1/raw/grass/0: 正しい",
                                   "1/raw/grass/0: 採用", "2/raw/grass/0: 正しい"])
def test_reply_requires_all_regions_without_duplicates_or_implicit_acceptance(suffix):
    with pytest.raises(ValueError):
        review.parse_reply("全画像・全提示領域確認済み\n" + suffix, ["1/raw/grass/0"])


def test_reply_preserves_three_values_and_reason():
    keys = ["1/raw/grass/0", "1/old/grass/0", "1/new/grass/0"]
    text = "全画像・全提示領域確認済み\n" + "\n".join(
        f"{key}: {value}；境界\u2028の指摘"
        for key, value in zip(keys, ["正しい", "誤り", "曖昧"], strict=True))
    # 領域返信は行単位。改行と解釈される文字を理由に含む場合は不備として返す。
    with pytest.raises(ValueError):
        review.parse_reply(text, keys)
    result = review.parse_reply(text.replace("\u2028", " "), keys)
    assert [result[key]["verdict"] for key in keys] == ["正しい", "誤り", "曖昧"]
    assert all(result[key]["reason"] == "境界 の指摘" for key in keys)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="隔離DB専用")
def test_v3_presentation_roundtrip_and_rejects_mixed_v2_v3_manifest(
    queue, asset, regional_payload, prep_source, tmp_path, monkeypatch,
):
    payload = regional_payload
    raw1 = tmp_path / "raw1.png"
    raw1.write_bytes(Path(payload["input_path"]).read_bytes())
    raw2 = tmp_path / "raw2.png"
    pixels2 = np.full((6, 8, 3), 120, dtype=np.uint8)
    Image.fromarray(pixels2).save(raw2, format="PNG")
    prep2_path = tmp_path / "prep2.png"
    prep2_path.write_bytes(raw2.read_bytes())

    asset2_id = uuid4()
    prep2_id = uuid4()
    with Session(queue.engine) as session, session.begin():
        a1 = session.get(Asset, asset)
        a1.storage_path = str(raw1)
        a1.sha256 = segment._hash(raw1)
        a1.width, a1.height = 8, 6
        a1.quality = {"metadata": {"issue180_evaluation": {
            "seed": 20261215, "sample_count": 1, "candidate_count": 2,
            "selection_sha256": "c" * 64, "plan_sha256": "a" * 64, "code_commit": "b" * 40,
            "number": 1, "stratum": "soil_path_sand"}}}
        retention.register_asset(session, a1, {}, "fixture")
        retention.register_file(session, asset, "fixture", payload["input_path"], "derived")

        a2 = Asset(
            id=asset2_id, source_id=a1.source_id, url="https://example.test/image-2",
            storage_path=str(raw2), sha256=segment._hash(raw2), width=8, height=6,
            domain=a1.domain, license_class=a1.license_class, retrieved_at=datetime.now(UTC),
            taxonomy_version=a1.taxonomy_version, scene_attributes={},
            quality={"metadata": {"issue180_evaluation": {
                "seed": 20261215, "sample_count": 2, "candidate_count": 2,
                "selection_sha256": "c" * 64, "plan_sha256": "a" * 64, "code_commit": "b" * 40,
                "number": 2, "stratum": "soil_path_sand"}}},
        )
        session.add(a2)
        session.flush()
        now = session.scalar(select(func.clock_timestamp()))
        session.add(ProcessingRun(
            id=prep2_id, stage="prep", license_class=a2.license_class,
            config_hash="d" * 64, parameters={}, output_paths={"image": str(prep2_path)},
            code_version="test", taxonomy_version=a2.taxonomy_version, node="fixture",
            started_at=now, finished_at=now,
        ))
        session.flush()
        session.add(Job(
            asset_id=asset2_id, stage="prep", status="succeeded",
            stage_config_hash="d" * 64, payload={}, run_id=prep2_id,
        ))
        retention.register_asset(session, a2, {}, "fixture")
        retention.register_file(session, asset2_id, "fixture", str(prep2_path), "derived")

    def predict(*args):
        semantic = np.full((6, 8), 52, dtype=np.uint8)
        soil_mask = np.zeros((6, 8), dtype=bool)
        soil_mask[:, :4] = True
        path_mask = np.ones((6, 8), dtype=bool)
        return semantic, [("ground_soil", soil_mask, 0.4), ("path_natural", path_mask, 0.9)], {}

    payload["prompts"] = {"ground_soil": "soil", "path_natural": "dirt path"}
    payload["host"] = "fixture"
    monkeypatch.setattr(segment_models, "predict_regions", predict)

    def run_seg(aid, base_payload, method, tag):
        current = {**base_payload, "method": method, "output_path": str(tmp_path / f"{tag}.json")}
        queue.enqueue("segment", aid, segment.config_hash(current), current)
        claim = queue.claim(("segment",))
        result = segment.prepare(claim)
        return queue.complete(
            claim, result.info,
            lambda s, run, data=result.data: segment.register(s, run, data),
            result.files,
        )

    old1 = run_seg(asset, payload, region_policy.METHOD, "a1-v1")
    new1_v3 = run_seg(asset, payload, region_policy.GROUND_V3_METHOD, "a1-v3")
    new1_v2 = run_seg(asset, payload, region_policy.GROUND_METHOD, "a1-v2")

    manifest_v3 = {
        "format": review.TEMPLATE, "seed": 20261215, "plan_sha256": "a" * 64,
        "candidate_count": 2, "sample_count": 1, "selection_sha256": "c" * 64,
        "code_commit": "b" * 40, "samples": [{
            "number": 1, "stratum": "soil_path_sand", "asset_id": str(asset),
            "raw_sha256": segment._hash(raw1), "prep_run_id": str(prep_source),
            "old_run_id": str(old1), "new_run_id": str(new1_v3),
        }],
    }
    mpath = tmp_path / "manifest-v3.json"
    mpath.write_bytes(review._json(manifest_v3))
    out_v3 = tmp_path / "presentation-v3"
    mapping = review.build(queue.engine, mpath, segment._hash(mpath), out_v3, host="fixture")
    assert review.validate_delivery(queue.engine, out_v3, mapping["presentation_run_id"]) == mapping
    reply_text = "全画像・全提示領域確認済み\n" + "\n".join(
        f"{key}: 正しい" for key in mapping["keys"])
    reply_id = review.record_reply(
        queue.engine, out_v3, mapping["presentation_run_id"],
        reply_text, tmp_path / "reply-v3.json")
    assert reply_id is not None

    # 新側runにv1を渡したmanifestは拒否される。
    bad_new = copy.deepcopy(manifest_v3)
    bad_new["samples"][0]["new_run_id"] = str(old1)
    bad_new_path = tmp_path / "manifest-v1-as-new.json"
    bad_new_path.write_bytes(review._json(bad_new))
    with pytest.raises(ValueError, match="ground-evidence"):
        review.build(queue.engine, bad_new_path, segment._hash(bad_new_path),
                     tmp_path / "presentation-bad-new", host="fixture")

    # 同一manifest内にv2とv3が混在する場合は拒否される。
    with Session(queue.engine) as session, session.begin():
        a1 = session.get(Asset, asset)
        meta = copy.deepcopy(a1.quality)
        meta["metadata"]["issue180_evaluation"]["sample_count"] = 2
        a1.quality = meta
    payload2 = {**payload, "input_path": str(prep2_path), "input_run_id": str(prep2_id),
                "input_sha256": segment._hash(prep2_path)}
    old2 = run_seg(asset2_id, payload2, region_policy.METHOD, "a2-v1")
    new2_v3 = run_seg(asset2_id, payload2, region_policy.GROUND_V3_METHOD, "a2-v3")
    mixed = {
        "format": review.TEMPLATE, "seed": 20261215, "plan_sha256": "a" * 64,
        "candidate_count": 2, "sample_count": 2, "selection_sha256": "c" * 64,
        "code_commit": "b" * 40, "samples": [
            {"number": 1, "stratum": "soil_path_sand", "asset_id": str(asset),
             "raw_sha256": segment._hash(raw1), "prep_run_id": str(prep_source),
             "old_run_id": str(old1), "new_run_id": str(new1_v2)},
            {"number": 2, "stratum": "soil_path_sand", "asset_id": str(asset2_id),
             "raw_sha256": segment._hash(raw2), "prep_run_id": str(prep2_id),
             "old_run_id": str(old2), "new_run_id": str(new2_v3)},
        ],
    }
    mixed_path = tmp_path / "manifest-mixed.json"
    mixed_path.write_bytes(review._json(mixed))
    with pytest.raises(ValueError, match="混在"):
        review.build(queue.engine, mixed_path, segment._hash(mixed_path),
                     tmp_path / "presentation-mixed", host="fixture")
