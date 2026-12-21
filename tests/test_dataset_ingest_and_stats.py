import json
import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from colorstats.analyze.color import config_hash, prepare
from colorstats.dataset.audit import load_dataset_sources_config
from colorstats.dataset.ingest import (
    build_offline_snapshot,
    decode_coco_segmentation,
    prepare_dataset_records,
    select_coco_candidates,
)
from colorstats.stats.dataset_stats import (
    circular_dh_summary,
    compute_material_priors,
    compute_relation_rules,
    render_support_report_markdown,
    summarize_dataset_snapshot,
    wrap_radians,
)
from colorstats.stats.snapshot import verify
from colorstats.stats.snapshot_cli import load_quality
from tests.test_color import claim_for, scene

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASET_SOURCES_PATH = REPO_ROOT / "configs" / "dataset_sources.yaml"
DATASET_STATS_PATH = REPO_ROOT / "configs" / "dataset_stats.yaml"


def _encode_coco_rle(mask: np.ndarray) -> dict:
    """テスト用のCOCO圧縮RLEエンコーダ。"""
    h, w = mask.shape
    flat = mask.reshape(-1, order="F").astype(np.uint8)
    counts: list[int] = []
    cur = 0
    run = 0
    for px in flat:
        if px == cur:
            run += 1
        else:
            counts.append(run)
            cur = int(px)
            run = 1
    counts.append(run)

    chars: list[str] = []
    for i, val in enumerate(counts):
        x = val - counts[i - 2] if i > 2 else val
        more = True
        while more:
            c = x & 0x1F
            x >>= 5
            more = (x != -1) if (c & 0x10) else (x != 0)
            if more:
                c |= 0x20
            chars.append(chr(c + 48))
    return {"size": [h, w], "counts": "".join(chars)}


def test_COCOのpolygonと非圧縮および圧縮RLEを正確にデコードする():
    mask = np.zeros((10, 12), dtype=bool)
    mask[2:6, 3:8] = True

    uncompressed = {
        "size": [10, 12],
        "counts": [
            32, 4, 6, 4, 6, 4, 6, 4, 6, 4, 44,
        ],
    }
    np.testing.assert_array_equal(decode_coco_segmentation(uncompressed, 12, 10), mask)

    compressed = _encode_coco_rle(mask)
    np.testing.assert_array_equal(decode_coco_segmentation(compressed, 12, 10), mask)

    poly = [[3, 2, 7, 2, 7, 5, 3, 5]]
    decoded_poly = decode_coco_segmentation(poly, 12, 10)
    assert decoded_poly.shape == (10, 12)
    assert decoded_poly[3, 4]
    assert not decoded_poly[0, 0]


def test_color_stageがhumanのPNGマスクと既存polygon_JSONを両方読み込める(tmp_path):
    source = tmp_path / "scene.png"
    scene().save(source)

    human_png = tmp_path / "human_mask.png"
    mask_arr = np.zeros((20, 20), dtype=np.uint8)
    mask_arr[:, :10] = 255
    Image.fromarray(mask_arr, mode="L").save(human_png)

    human_json = tmp_path / "human_poly.json"
    human_json.write_text(
        json.dumps(
            {"format": "polygon-pixels-v1", "points": [[15, 0], [20, 0], [20, 20], [15, 20]]}
        ),
        encoding="utf-8",
    )

    claim = claim_for(
        source,
        tmp_path / "colors.json",
        region_run_id="seg-run",
        regions=[
            {
                "region_id": "r1",
                "label_source": "human",
                "mask_path": str(human_png),
                "size": [20, 20],
            },
            {
                "region_id": "r2",
                "label_source": "human",
                "mask_path": str(human_json),
                "size": [20, 20],
            },
        ],
    )
    claim = replace(claim, config_hash=config_hash(claim.payload))
    prepared = prepare(claim)
    assert [r["area"] for r in prepared.data["regions"]] == [200, 100]
    assert len(prepared.data["relations"]) == 1


def test_dataset_stats設定がload_qualityで読み込め非dataset設定のevaluation欠落を拒否する(
    tmp_path,
):
    quality = load_quality(DATASET_STATS_PATH)
    assert quality["segment"]["method"] == "dataset-mask-v1"
    assert quality["group_members"]["real_building/wall_main"] == ["wall_main", "gable_wall"]
    assert quality["group_members"]["real_building/path"] == ["path", "path_natural"]
    assert "roof_surface" in quality["supported_by_domain"]["real_building"]

    bad_cfg = tmp_path / "bad_stats.yaml"
    bad_cfg.write_text(
        "segment:\n  method: sam2-dino\nsupported_by_domain: {}\ngroup_members: {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="evaluation"):
        load_quality(bad_cfg)


def test_円周dhのプラマイπ境界正規化と無彩色除外および一対多ペア除外():
    assert wrap_radians(math.pi) == -math.pi
    assert wrap_radians(-math.pi) == -math.pi
    assert wrap_radians(3 * math.pi) == -math.pi

    # +π - 0.1 と -π + 0.1 の円周平均は -π（+π は -π へ正規化）
    dh = circular_dh_summary([(math.pi - 0.1, 1.0), (-math.pi + 0.1, 1.0)])
    assert -math.pi <= dh["origin"] < math.pi
    assert abs(dh["origin"] - (-math.pi)) < 1e-9
    assert dh["quantiles"][0] == pytest.approx(-0.1, abs=1e-6)
    assert dh["quantiles"][-1] == pytest.approx(0.1, abs=1e-6)

    role_order = ["wall_main", "roof", "floor"]
    # img1: wall_main と roof（有彩色、hue 170度 -> -170度 = +20度 = +pi/9）
    # img2: wall_main（無彩色 C=0.01 <= 0.02）と roof -> dh除外
    # img3: wall_main が2件（一対多）と roof -> ペアごと除外
    h1 = math.radians(170.0)
    h2 = math.radians(-170.0)
    c = 0.1
    per_asset = {
        "img1": {
            "wall_main": [(0.6, c * math.cos(h1), c * math.sin(h1))],
            "roof": [(0.4, c * math.cos(h2), c * math.sin(h2))],
        },
        "img2": {
            "wall_main": [(0.5, 0.01, 0.0)],
            "roof": [(0.3, c * math.cos(h2), c * math.sin(h2))],
        },
        "img3": {
            "wall_main": [(0.5, 0.1, 0.0), (0.6, 0.0, 0.1)],
            "roof": [(0.4, 0.1, 0.0)],
        },
    }
    subjects = {"img1": "s1", "img2": "s2", "img3": "s3"}
    whens = {
        "img1": [{}, {"style": "medieval"}],
        "img2": [{}],
        "img3": [{}],
    }
    rules, report = compute_relation_rules(
        per_asset, subjects, whens, role_order, min_subjects=1, min_n_eff=1.0
    )
    pair_stats = report["wall_main->roof"]
    assert pair_stats["n"] == 2
    assert pair_stats["subjects"] == 2
    assert pair_stats["chromatic_n"] == 1
    assert pair_stats["achromatic_excluded"] == 1
    assert pair_stats["one_to_many_excluded"] == 1

    root_rule = next(r for r in rules if r["when"] == {} and r["pair"] == ["wall_main", "roof"])
    assert root_rule["dh"]["origin"] == pytest.approx(math.radians(20.0), abs=1e-6)
    assert root_rule["dh"]["quantiles"] == pytest.approx([0.0] * 5, abs=1e-6)
    assert any(r["when"] == {"style": "medieval"} for r in rules)

    # 全共起10 subjects・有彩色1 subject -> 全体ゲート通過だが有彩色ゲートは未達
    ten_assets = {
        "c0": {"wall_main": [(0.6, 0.1, 0.0)], "roof": [(0.4, 0.0, 0.1)]},
        **{
            f"a{i}": {"wall_main": [(0.6, 0.005, 0.0)], "roof": [(0.4, 0.005, 0.0)]}
            for i in range(1, 10)
        },
    }
    ten_subjects = {k: f"sub-{k}" for k in ten_assets}
    ten_whens = {k: [{}] for k in ten_assets}
    _, ten_report = compute_relation_rules(
        ten_assets, ten_subjects, ten_whens, role_order, min_subjects=10, min_n_eff=10.0
    )
    rel_10 = ten_report["wall_main->roof"]
    assert rel_10["subjects"] == 10
    assert rel_10["gate_passed"] is True
    assert rel_10["chromatic_subjects"] == 1
    assert rel_10["chromatic_nEff"] == 1.0
    assert rel_10["chromatic_gate_passed"] is False


def test_実測材質集計がSubject単位で正規化し未観測や材質なし部位を補造しない():
    per_asset_mat = {
        # s1(2画像): img1はbrick:wood=2:1, img2はbrickのみ -> s1平均 brick=5/6, wood=1/6
        "img1": {"wall_main": {"brick": 0.2, "wood": 0.1}},
        "img2": {"wall_main": {"brick": 0.3}},
        # subject s2 に1画像: stone のみ -> s2平均 stone=1.0
        "img3": {"wall_main": {"stone": 0.4}},
    }
    subjects = {"img1": "s1", "img2": "s1", "img3": "s2"}
    whens = {"img1": [{}], "img2": [{}], "img3": [{}]}
    priors, report = compute_material_priors(
        per_asset_mat,
        subjects,
        whens,
        ["wall_main", "roof", "floor"],
        {"brick", "wood", "stone", "plaster"},
        min_subjects=1,
        min_n_eff=1.0,
    )
    assert len(priors) == 1
    assert priors[0]["when"] == {}
    wall_probs = priors[0]["roles"]["wall_main"]
    assert "roof" not in priors[0]["roles"]
    assert "floor" not in priors[0]["roles"]
    assert "plaster" not in wall_probs
    assert sum(wall_probs.values()) == pytest.approx(1.0, abs=1e-6)
    assert wall_probs["brick"] == pytest.approx((5 / 6) / 2, abs=1e-6)
    assert wall_probs["wood"] == pytest.approx((1 / 6) / 2, abs=1e-6)
    assert wall_probs["stone"] == pytest.approx(0.5, abs=1e-6)
    assert report["wall_main:brick"]["subjects"] == 1
    assert report["wall_main:stone"]["subjects"] == 1


def test_合成画像から取込みと固定snapshot生成と支持範囲レポートと再実行ハッシュ一致を検証する(
    tmp_path,
):
    img_dir = tmp_path / "images"
    img_dir.mkdir()

    # img 101 (PDM): wall-brick(赤) + wall-wood(緑) + roof(青) + person(黄)
    # img 102 (CC BY 2.0, Alice 10:00): wall-stone(オレンジ) + floor-wood(紫)
    # img 103 (CC BY 2.0, Alice 10:15 -> 102と同一subjectクラスタ): wall-brick(赤)
    # img 104 (CC BY 2.0, Bob, img 103と同一バイト列 -> SHA-256重複除外)
    # img 105 (CC BY 2.0, Carol, 停止台帳登録 -> retention_stop除外)
    # img 106 (CC BY-SA 2.0 -> D15除外)
    arr101 = np.full((40, 40, 3), (120, 120, 120), dtype=np.uint8)
    arr101[:, :16] = (180, 60, 50)  # wall-brick
    arr101[:20, 16:28] = (70, 150, 70)  # wall-wood
    arr101[20:, 20:] = (60, 80, 180)  # roof
    arr101[0:10, 0:10] = (230, 220, 40)  # person が wall-brick の一部を覆う
    Image.fromarray(arr101).save(img_dir / "000000000101.png")

    arr102 = np.full((40, 40, 3), (200, 120, 50), dtype=np.uint8)
    arr102[20:, :] = (130, 70, 160)
    Image.fromarray(arr102).save(img_dir / "000000000102.png")

    arr103 = np.full((40, 40, 3), (190, 55, 55), dtype=np.uint8)
    Image.fromarray(arr103).save(img_dir / "000000000103.png")
    # 104 は 103 と完全同一バイト列
    (img_dir / "000000000104.png").write_bytes((img_dir / "000000000103.png").read_bytes())

    arr105 = np.full((40, 40, 3), (90, 160, 110), dtype=np.uint8)
    Image.fromarray(arr105).save(img_dir / "000000000105.png")

    def rect_rle(y0: int, y1: int, x0: int, x1: int) -> dict:
        m = np.zeros((40, 40), dtype=bool)
        m[y0:y1, x0:x1] = True
        return _encode_coco_rle(m)

    coco_json = tmp_path / "stuff_sample.json"
    coco_json.write_text(
        json.dumps(
            {
                "licenses": [
                    {
                        "id": 4,
                        "url": "http://creativecommons.org/licenses/by/2.0/",
                        "name": "Attribution License",
                    },
                    {
                        "id": 5,
                        "url": "http://creativecommons.org/licenses/by-sa/2.0/",
                        "name": "Attribution-ShareAlike License",
                    },
                    {
                        "id": 7,
                        "url": "http://flickr.com/commons/usage/",
                        "name": "No known copyright restrictions",
                    },
                ],
                "categories": [
                    {"id": 1, "name": "person"},
                    {"id": 171, "name": "wall-brick"},
                    {"id": 176, "name": "wall-wood"},
                    {"id": 174, "name": "wall-stone"},
                    {"id": 150, "name": "roof"},
                    {"id": 122, "name": "floor-wood"},
                ],
                "images": [
                    {
                        "id": 101,
                        "file_name": "000000000101.png",
                        "license": 7,
                        "width": 40,
                        "height": 40,
                        "flickr_url": "http://farm1.staticflickr.com/1/9001_aa_z.jpg",
                        "date_captured": "2014-01-01 10:00:00",
                    },
                    {
                        "id": 102,
                        "file_name": "000000000102.png",
                        "license": 4,
                        "width": 40,
                        "height": 40,
                        "flickr_url": "http://farm1.staticflickr.com/1/9002_aa_z.jpg",
                        "date_captured": "2014-01-01 10:00:00",
                    },
                    {
                        "id": 103,
                        "file_name": "000000000103.png",
                        "license": 4,
                        "width": 40,
                        "height": 40,
                        "flickr_url": "http://farm1.staticflickr.com/1/9003_aa_z.jpg",
                        "date_captured": "2014-01-01 10:15:00",
                    },
                    {
                        "id": 104,
                        "file_name": "000000000104.png",
                        "license": 4,
                        "width": 40,
                        "height": 40,
                        "flickr_url": "http://farm1.staticflickr.com/1/9004_aa_z.jpg",
                        "date_captured": "2014-01-02 10:00:00",
                    },
                    {
                        "id": 105,
                        "file_name": "000000000105.png",
                        "license": 4,
                        "width": 40,
                        "height": 40,
                        "flickr_url": "http://farm1.staticflickr.com/1/9005_aa_z.jpg",
                        "date_captured": "2014-01-03 10:00:00",
                    },
                    {
                        "id": 106,
                        "file_name": "000000000105.png",
                        "license": 5,
                        "width": 40,
                        "height": 40,
                        "flickr_url": "http://farm1.staticflickr.com/1/9006_aa_z.jpg",
                        "date_captured": "2014-01-04 10:00:00",
                    },
                ],
                "annotations": [
                    # img 101: wall-brick(640px), wall-wood(240px), roof(400px), person(100px)
                    {
                        "id": 1,
                        "image_id": 101,
                        "category_id": 171,
                        "area": 640,
                        "segmentation": rect_rle(0, 40, 0, 16),
                    },
                    {
                        "id": 2,
                        "image_id": 101,
                        "category_id": 176,
                        "area": 240,
                        "segmentation": rect_rle(0, 20, 16, 28),
                    },
                    {
                        "id": 3,
                        "image_id": 101,
                        "category_id": 150,
                        "area": 400,
                        "segmentation": rect_rle(20, 40, 20, 40),
                    },
                    {
                        "id": 4,
                        "image_id": 101,
                        "category_id": 1,
                        "area": 100,
                        "segmentation": rect_rle(0, 10, 0, 10),
                    },
                    # img 102: wall-stone(800px), floor-wood(800px)
                    {
                        "id": 5,
                        "image_id": 102,
                        "category_id": 174,
                        "area": 800,
                        "segmentation": rect_rle(0, 20, 0, 40),
                    },
                    {
                        "id": 6,
                        "image_id": 102,
                        "category_id": 122,
                        "area": 800,
                        "segmentation": rect_rle(20, 40, 0, 40),
                    },
                    # img 103, 104, 105: wall-brick(1600px)
                    {
                        "id": 7,
                        "image_id": 103,
                        "category_id": 171,
                        "area": 1600,
                        "segmentation": rect_rle(0, 40, 0, 40),
                    },
                    {
                        "id": 8,
                        "image_id": 104,
                        "category_id": 171,
                        "area": 1600,
                        "segmentation": rect_rle(0, 40, 0, 40),
                    },
                    {
                        "id": 9,
                        "image_id": 105,
                        "category_id": 171,
                        "area": 1600,
                        "segmentation": rect_rle(0, 40, 0, 40),
                    },
                    {
                        "id": 10,
                        "image_id": 106,
                        "category_id": 171,
                        "area": 1600,
                        "segmentation": rect_rle(0, 40, 0, 40),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    oi_csv = tmp_path / "openimages.csv"
    oi_csv.write_text(
        "ImageID,Subset,OriginalURL,OriginalLandingURL,License,AuthorProfileURL,Author,Title\n"
        "oi2,train,https://f/9002_aa_o.jpg,https://www.flickr.com/photos/u1/9002,https://creativecommons.org/licenses/by/2.0/,https://p/u1,Alice,T2\n"
        "oi3,train,https://f/9003_aa_o.jpg,https://www.flickr.com/photos/u1/9003,https://creativecommons.org/licenses/by/2.0/,https://p/u1,Alice,T3\n"
        "oi4,train,https://f/9004_aa_o.jpg,https://www.flickr.com/photos/u2/9004,https://creativecommons.org/licenses/by/2.0/,https://p/u2,Bob,T4\n"
        "oi5,train,https://f/9005_aa_o.jpg,https://www.flickr.com/photos/u3/9005,https://creativecommons.org/licenses/by/2.0/,https://p/u3,Carol,T5\n",
        encoding="utf-8",
    )

    cfg = load_dataset_sources_config(DATASET_SOURCES_PATH)
    ds_cfg = cfg["datasets"]["coco_stuff_164k"]
    selected = select_coco_candidates(
        [coco_json], ds_cfg, openimages_attribution_csvs=[oi_csv]
    )
    # 106(CC BY-SA)は除外、101..105 の5件が候補
    assert selected["d15_eligible_images"] == 5
    assert len(selected["selected_candidates"]) == 5

    work_dir = tmp_path / "work"
    prepared = prepare_dataset_records(
        selected["selected_candidates"],
        image_dirs=[img_dir],
        output_dir=work_dir,
        dataset_config=ds_cfg,
        stopped_urls={"https://www.flickr.com/photos/u3/9005"},
    )
    # 104はSHA-256重複除外、105はretention_stop除外 -> 101, 102, 103 の3枚が残る
    assert prepared["exclusions"]["sha256_duplicate"] == 1
    assert prepared["exclusions"]["retention_stop"] == 1
    assert [r["image_id"] for r in prepared["records"]] == ["101", "102", "103"]

    # 102 と 103 は同一撮影者 Alice + 15分差 -> 同一 subject_id
    rec_by_id = {r["image_id"]: r for r in prepared["records"]}
    assert rec_by_id["102"]["subject_id"] == rec_by_id["103"]["subject_id"]
    assert rec_by_id["101"]["subject_id"] != rec_by_id["102"]["subject_id"]
    # 101 は person マスクが生成され、wall-brick の有効面積比は (640 - 100) / 1600 = 0.3375
    assert rec_by_id["101"]["person_mask_path"] is not None
    wb_101 = next(r for r in rec_by_id["101"]["regions"] if r["source_class"] == "wall-brick")
    assert wb_101["area_ratio"] == pytest.approx(540 / 1600, abs=1e-6)

    quality = load_quality(DATASET_STATS_PATH)
    snap1 = tmp_path / "snap1"
    snap2 = tmp_path / "snap2"
    m1 = build_offline_snapshot(prepared["records"], snap1, quality=quality)
    m2 = build_offline_snapshot(prepared["records"], snap2, quality=quality)

    # 64桁SHA-256 snapshot_id と再実行完全一致・verify通過
    assert len(m1["snapshot_id"]) == 64
    assert m1["snapshot_id"] == m2["snapshot_id"]
    verify(snap1, m1["snapshot_id"])

    report = summarize_dataset_snapshot(
        snap1, m1["snapshot_id"], dataset_config=ds_cfg, min_subjects=1, min_n_eff=1.0
    )
    # C3二重加算防止: img 101 に wall-brick と wall-wood があるが wall_main の n は 3枚(101,102,103)
    assert report["palettePrior"][0]["when"] == {}
    wall_pal = report["palettePrior"][0]["roles"]["wall_main"]
    assert wall_pal["n"] == 3
    assert wall_pal["subjects"] == 2
    assert 0 <= wall_pal["nEff"] <= wall_pal["subjects"] <= wall_pal["n"]

    # 実測材質: roof に材質を人工補造していない・plaster混入なし
    mat_roles = report["materialPrior"][0]["roles"]
    assert "wall_main" in mat_roles
    assert "floor" in mat_roles
    assert "roof" not in mat_roles
    assert "plaster" not in mat_roles["wall_main"]
    assert sum(mat_roles["wall_main"].values()) == pytest.approx(1.0, abs=1e-6)
    assert mat_roles["floor"] == {"wood": 1.0}

    # 共起関係: wall_main->roof (img 101), wall_main->floor (img 102)
    pairs = {tuple(r["pair"]) for r in report["relationRule"]}
    assert ("wall_main", "roof") in pairs
    assert ("wall_main", "floor") in pairs

    # 異なる2つの一時ディレクトリに同一画像を配置しても snapshot_id が完全一致する
    dir_a = tmp_path / "place_a"
    dir_b = tmp_path / "place_b"
    (dir_a / "images").mkdir(parents=True)
    (dir_b / "images").mkdir(parents=True)
    for src in img_dir.iterdir():
        (dir_a / "images" / src.name).write_bytes(src.read_bytes())
        (dir_b / "images" / src.name).write_bytes(src.read_bytes())

    prep_a = prepare_dataset_records(
        selected["selected_candidates"],
        image_dirs=[dir_a / "images"],
        output_dir=dir_a / "work",
        dataset_config=ds_cfg,
        stopped_urls={"https://www.flickr.com/photos/u3/9005"},
    )
    prep_b = prepare_dataset_records(
        selected["selected_candidates"],
        image_dirs=[dir_b / "images"],
        output_dir=dir_b / "work",
        dataset_config=ds_cfg,
        stopped_urls={"https://www.flickr.com/photos/u3/9005"},
    )
    ma = build_offline_snapshot(prep_a["records"], dir_a / "snap", quality=quality)
    mb = build_offline_snapshot(prep_b["records"], dir_b / "snap", quality=quality, max_workers=2)
    assert ma["snapshot_id"] == m1["snapshot_id"]
    assert mb["snapshot_id"] == m1["snapshot_id"]

    # provenance にダミー帰属や最終配布ライセンスが混入せず個別帰属件数が記録される
    prov = report["provenance"]
    assert "dataLicense" not in prov
    assert prov["annotation_license"] == "cc-by-4.0"
    assert prov["source_licenses"] == {"cc-by-2.0": 2, "pdm": 1}
    assert prov["individual_attributions_in_snapshot"] == 3
    assert prov["cc_by_attributed_in_snapshot"] == 2
    assert all(
        "Flickr CC BY 2.0 contributors" not in str(a) for a in prov["annotation_attributions"]
    )

    md = render_support_report_markdown(report)
    assert m1["snapshot_id"] in md
    assert "`wall_main`" in md
    assert "`wall_main:brick`" in md
    assert "有彩色subjects" in md
