import json
from pathlib import Path

import pytest

from colorstats.dataset.audit import (
    audit_coco_metadata,
    audit_openimages_metadata,
    cluster_subjects,
    evaluate_image_d15,
    extract_flickr_photo_id,
    is_attribution_pending,
    load_dataset_sources_config,
    load_openimages_flickr_attributions,
    normalize_license,
    summarize_role_material_stats,
    validate_dataset_provenance,
    validate_sources_against_taxonomy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_DIR = REPO_ROOT / "taxonomy"
DATASET_SOURCES_PATH = REPO_ROOT / "configs" / "dataset_sources.yaml"


@pytest.mark.parametrize(
    "raw_license,expected_allowed",
    [
        ("cc0", True),
        ("https://creativecommons.org/publicdomain/zero/1.0/", True),
        ("pd", True),
        ("pdm", True),
        ("http://flickr.com/commons/usage/", True),
        ("http://www.usa.gov/copyright.shtml", True),
        ("https://creativecommons.org/licenses/by/2.0/", True),
        ("https://creativecommons.org/licenses/by/4.0/", True),
        ("https://creativecommons.org/licenses/by-sa/2.0/", False),
        ("https://creativecommons.org/licenses/by-nc/2.0/", False),
        ("https://creativecommons.org/licenses/by-nc-sa/2.0/", False),
        ("https://creativecommons.org/licenses/by-nc-nd/2.0/", False),
        ("https://creativecommons.org/licenses/by-nd/2.0/", False),
        ("all rights reserved", False),
    ],
)
def test_ライセンス区分によるD15許可と除外を判定する(raw_license, expected_allowed):
    record = {
        "image_id": "img-1",
        "source": "flickr",
        "license": raw_license,
        "author": "Alice Photographer",
        "url": "https://example.org/photos/1",
    }
    result = evaluate_image_d15(record)
    assert result["eligible"] is expected_allowed
    if not expected_allowed:
        assert result["reasons"]


@pytest.mark.parametrize(
    "author,url",
    [
        (None, "https://example.org/1"),
        ("", "https://example.org/1"),
        ("unknown", "https://example.org/1"),
        ("N/A", "https://example.org/1"),
        ("anonymous", "https://example.org/1"),
        ("-", "https://example.org/1"),
        ("Alice", None),
        ("Alice", ""),
        ("Alice", "unknown"),
        ("Alice", "none"),
    ],
)
def test_CCBYの帰属欠落およびダミー補完を厳密拒否する(author, url):
    record = {
        "image_id": "img-ccby",
        "source": "coco_flickr",
        "license": "https://creativecommons.org/licenses/by/2.0/",
        "author": author,
        "url": url,
    }
    result = evaluate_image_d15(record)
    assert result["eligible"] is False
    assert "missing_attribution" in result["reasons"]


def test_データセットprovenanceのライセンスと帰属キー整合を検証する():
    valid = {
        "dataLicense": "cc-by-4.0",
        "licenses": {"cc-by-2.0": 10, "pdm": 2},
        "attributions": [
            {
                "source": "Open Images V7",
                "author": "Google LLC",
                "license": "cc-by-4.0",
                "url": "https://storage.googleapis.com/openimages/web/index.html",
            },
            {
                "source": "Flickr",
                "author": "Contributor",
                "license": "cc-by-2.0",
                "url": "https://www.flickr.com/",
            },
        ],
    }
    assert validate_dataset_provenance(valid) == []

    missing_attr = {
        "dataLicense": "cc-by-4.0",
        "licenses": {"cc-by-2.0": 10},
        "attributions": [],
    }
    errors = validate_dataset_provenance(missing_attr)
    assert "missing_annotation_attribution:cc-by-4.0" in errors
    assert "missing_attribution_for_license:cc-by-2.0" in errors

    sa_annotation = {
        "dataLicense": "cc-by-sa-4.0",
        "licenses": {"cc-by-sa-4.0": 5},
        "attributions": [],
    }
    assert any(
        "annotation_license_not_allowed" in e
        for e in validate_dataset_provenance(sa_annotation)
    )


def test_保守的被写体クラスタリングで同一撮影者の近接撮影と同一ハッシュを束ねる():
    records = [
        {
            "image_id": "a1",
            "author": "Bob Smith",
            "date_captured": "2020-05-01 10:00:00",
            "sha256": "1111",
            "phash": "0000000000000000",
        },
        {
            "image_id": "a2",
            "author": "bob smith",
            "date_captured": "2020-05-01 10:15:00",
            "sha256": "2222",
            "phash": "ffffffffffffffff",
        },
        {
            "image_id": "a3",
            "author": "Bob Smith",
            "date_captured": "2020-05-02 10:00:00",
            "sha256": "3333",
            "phash": "0f0f0f0f0f0f0f0f",
        },
        {
            "image_id": "b1",
            "author": "Carol",
            "date_captured": "2020-05-01 10:00:00",
            "sha256": "1111",
            "phash": "aaaaaaaaaaaaaaaa",
        },
        {
            "image_id": "c1",
            "author": "Dave",
            "date_captured": "2020-05-01 10:00:00",
            "sha256": "4444",
            "phash": "0000000000000001",
        },
    ]
    clusters = cluster_subjects(records, max_time_gap_seconds=3600, max_phash_distance=6)
    # a1, a2(近接時刻), b1(同一sha256), c1(pHash距離1) は同一クラスタ
    assert len({clusters["a1"], clusters["a2"], clusters["b1"], clusters["c1"]}) == 1
    # a3(翌日) は別クラスタ
    assert clusters["a3"] != clusters["a1"]


def test_屋外フィルタと最小面積とKish実効サンプルサイズを計算する():
    image_classes = {
        "img1": [("wall-brick", 0.4), ("tree", 0.2)],
        "img2": [("wall-brick", 0.3)],
        "img3": [("wall-brick", 0.5), ("bed", 0.2)],  # 屋内指標あり -> 除外
        "img4": [("wall-brick", 0.005)],  # 最小面積未満 -> 除外
    }
    subject_map = {"img1": "s1", "img2": "s1", "img3": "s2", "img4": "s3"}
    class_mapping = {
        "wall-brick": {"part": "wall_main", "role": "wall_main", "material": "brick"},
        "tree": {"terrain": "vegetation_tree_canopy", "role": None, "material": "plant"},
    }
    summary = summarize_role_material_stats(
        image_classes,
        subject_map,
        class_mapping,
        indoor_classes={"bed"},
        min_area_ratio=0.01,
        min_subjects=10,
        min_n_eff=10.0,
    )
    assert summary["indoor_excluded_images"] == 1
    assert summary["area_excluded_annotations"] == 1
    wall = summary["roles"]["wall_main"]
    assert wall["n"] == 2
    assert wall["subjects"] == 1
    assert wall["nEff"] == 1.0
    assert wall["gate_passed"] is False


def test_dataset_sources設定がtaxonomyとcolorpack語彙に整合する(tmp_path):
    vocab = {
        "formatVersion": 1,
        "vocabularyVersion": "1.0.0",
        "roleParts": {
            "foundation": ["plinth", "stairs_entry"],
            "wall_main": ["wall_main", "gable_wall"],
            "wall_secondary": ["wall_secondary"],
            "frame": ["column", "beam", "half_timber"],
            "roof": ["roof_surface"],
            "trim": ["eave", "ridge", "gable_trim", "cornice", "band_course"],
            "window_frame": ["window_frame"],
            "floor": ["floor_visible"],
            "path": ["path", "path_natural"],
            "accent": ["accent_other"],
        },
        "materials": [
            "stone",
            "brick",
            "wood",
            "plaster",
            "terracotta",
            "concrete",
            "metal",
            "glass",
            "soil",
            "sand",
            "plant",
            "wool",
            "ice_snow",
            "ore",
            "mineral",
            "light",
            "liquid",
            "other",
        ],
    }
    vocab_path = tmp_path / "colorpack-vocabulary.json"
    vocab_path.write_text(json.dumps(vocab), encoding="utf-8")

    config = load_dataset_sources_config(DATASET_SOURCES_PATH)
    validate_sources_against_taxonomy(config, TAXONOMY_DIR, vocab_path)

    # 材質不明の wall-other に根拠なく材質を割り当てていないことを確認
    assert config["selected_dataset"] == "coco_stuff_164k"
    assert config["selection_status"] == "selected_with_offline_attribution_join"
    coco_map = config["datasets"]["coco_stuff_164k"]["class_mapping"]
    assert coco_map["wall-other"]["material"] is None
    for spec in coco_map.values():
        assert spec.get("material") != "plaster"

    for ds in config["datasets"].values():
        assert validate_dataset_provenance(ds["provenance"]) == []
        for lic in ds["allowed_licenses"]:
            assert "-sa" not in normalize_license(lic)


def test_COCOとOpenImagesの監査パイプラインが合成メタデータで決定的に動作する(tmp_path):
    coco_json = tmp_path / "instances_sample.json"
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
                    {"id": 171, "name": "wall-brick"},
                    {"id": 168, "name": "tree"},
                    {"id": 65, "name": "bed"},
                ],
                "images": [
                    {"id": 1, "license": 4, "width": 100, "height": 100, "flickr_url": "https://f/1.jpg"},
                    {"id": 2, "license": 7, "width": 100, "height": 100, "flickr_url": "https://f/2.jpg"},
                    {"id": 3, "license": 4, "width": 100, "height": 100, "flickr_url": "https://f/3.jpg"},
                    {"id": 4, "license": 5, "width": 100, "height": 100, "flickr_url": "https://f/4.jpg"},
                ],
                "annotations": [
                    {"id": 10, "image_id": 1, "category_id": 171, "area": 2000},
                    {"id": 11, "image_id": 2, "category_id": 171, "area": 2000},
                    {"id": 12, "image_id": 2, "category_id": 168, "area": 1500},
                    {"id": 13, "image_id": 3, "category_id": 171, "area": 2000},
                    {"id": 14, "image_id": 3, "category_id": 65, "area": 2000},
                    {"id": 15, "image_id": 4, "category_id": 171, "area": 2000},
                ],
            }
        ),
        encoding="utf-8",
    )
    config = load_dataset_sources_config(DATASET_SOURCES_PATH)
    coco_cfg = config["datasets"]["coco_stuff_164k"]
    coco_res = audit_coco_metadata(
        [coco_json],
        class_mapping=coco_cfg["class_mapping"],
        indoor_classes=set(coco_cfg["indoor_indicator_classes"]),
    )
    assert coco_res["total_images"] == 4
    assert coco_res["eligible_images"] == 1
    assert coco_res["exclusion_reason_counts"]["missing_attribution"] == 3
    assert coco_res["stats"]["roles"]["wall_main"]["n"] == 1
    assert coco_res["stats"]["qualified_target_images"] == 1
    assert coco_res["stats"]["qualified_building_role_images"] == 1
    assert coco_res["stats"]["qualified_terrain_images"] == 1

    # attribution補完対象（cc-by-2.0のみ、cc-by-sa-2.0は除外）の分離集計と合算集計を確認
    pending = coco_res["attribution_pending"]
    assert pending["candidate_images"] == 2
    assert pending["license_counts"] == {"cc-by-2.0": 2}
    assert pending["author_clustering_available"] is False
    assert pending["pending_only_stats"]["indoor_excluded_images"] == 1
    assert pending["pending_only_stats"]["qualified_target_images"] == 1
    assert pending["pending_only_stats"]["roles"]["wall_main"]["n"] == 1
    assert pending["combined_with_eligible_images"] == 3
    assert pending["combined_with_eligible_stats"]["qualified_target_images"] == 2
    assert pending["combined_with_eligible_stats"]["roles"]["wall_main"]["n"] == 2
    assert pending["combined_with_eligible_stats"]["role_materials"]["wall_main:brick"]["n"] == 2

    # is_attribution_pending の境界条件
    assert is_attribution_pending(
        evaluate_image_d15(
            {
                "image_id": "p1",
                "source": "coco_flickr",
                "license": "http://creativecommons.org/licenses/by/2.0/",
                "author": None,
                "url": "https://f/1.jpg",
            }
        )
    )
    assert not is_attribution_pending(
        evaluate_image_d15(
            {
                "image_id": "p2",
                "source": "coco_flickr",
                "license": "http://creativecommons.org/licenses/by-sa/2.0/",
                "author": None,
                "url": "https://f/2.jpg",
            }
        )
    )
    assert not is_attribution_pending(
        evaluate_image_d15(
            {
                "image_id": "p3",
                "source": "coco_flickr",
                "license": "http://flickr.com/commons/usage/",
                "author": None,
                "url": "https://f/3.jpg",
            }
        )
    )

    oi_img = tmp_path / "images.csv"
    oi_img.write_text(
        "ImageID,Subset,OriginalURL,OriginalLandingURL,License,AuthorProfileURL,Author,Title\n"
        "id1,val,https://u/1,https://l/1,https://creativecommons.org/licenses/by/2.0/,https://p/1,Alice,T1\n",
        encoding="utf-8",
    )
    oi_seg = tmp_path / "seg.csv"
    oi_seg.write_text(
        "MaskPath,ImageID,LabelName,BoxID,BoxXMin,BoxXMax,BoxYMin,BoxYMax,PredictedIoU,Clicks\n"
        "m1,id1,/m/0c9ph5,b1,0.1,0.5,0.1,0.5,0.9,\n",
        encoding="utf-8",
    )
    oi_desc = tmp_path / "desc.csv"
    oi_desc.write_text("/m/0c9ph5,Flower\n", encoding="utf-8")
    oi_classes = tmp_path / "classes.txt"
    oi_classes.write_text("/m/0c9ph5\n", encoding="utf-8")

    oi_cfg = config["datasets"]["open_images_v7"]
    oi_res = audit_openimages_metadata(
        [oi_img],
        [oi_seg],
        oi_desc,
        oi_classes,
        class_mapping=oi_cfg["class_mapping"],
        indoor_classes=set(oi_cfg["indoor_indicator_classes"]),
    )
    assert oi_res["eligible_images"] == 1
    assert oi_res["stats"]["roles"]["vegetation_low"]["n"] == 1


def test_OpenImages公式CSVのオフライン照合で帰属補完と被写体クラスタリングを行う(tmp_path):
    assert (
        extract_flickr_photo_id("http://farm4.staticflickr.com/3859/15276702002_4c8e11c657_z.jpg")
        == "15276702002"
    )
    assert (
        extract_flickr_photo_id("https://www.flickr.com/photos/125612851@N04/15276702002/")
        == "15276702002"
    )
    assert extract_flickr_photo_id("https://example.org/image.jpg") is None

    oi_csv = tmp_path / "openimages_images.csv"
    oi_csv.write_text(
        "ImageID,Subset,OriginalURL,OriginalLandingURL,License,AuthorProfileURL,Author,Title\n"
        "oi1,train,https://farm1.staticflickr.com/1/1001_aa_o.jpg,https://www.flickr.com/photos/u1/1001,https://creativecommons.org/licenses/by/2.0/,https://www.flickr.com/people/u1/,Alice,T1\n"
        "oi2,train,https://farm1.staticflickr.com/1/1002_bb_o.jpg,https://www.flickr.com/photos/u1/1002,https://creativecommons.org/licenses/by/2.0/,https://www.flickr.com/people/u1/,Alice,T2\n"
        "oi3,train,https://farm1.staticflickr.com/1/1003_cc_o.jpg,https://www.flickr.com/photos/u2/1003,https://creativecommons.org/licenses/by/4.0/,https://www.flickr.com/people/u2/,Bob,T3\n"
        "oi4,train,https://farm1.staticflickr.com/1/1004_dd_o.jpg,https://www.flickr.com/photos/u3/1004,https://creativecommons.org/licenses/by/2.0/,https://www.flickr.com/people/u3/,unknown,T4\n",
        encoding="utf-8",
    )
    lookup = load_openimages_flickr_attributions(
        [oi_csv],
        target_photo_ids={"1001", "1002", "1003", "1004"},
    )
    assert set(lookup.keys()) == {"1001", "1002", "1003"}

    coco_json = tmp_path / "coco_sample.json"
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
                        "id": 7,
                        "url": "http://flickr.com/commons/usage/",
                        "name": "No known copyright restrictions",
                    },
                ],
                "categories": [{"id": 171, "name": "wall-brick"}],
                "images": [
                    {
                        "id": 1,
                        "license": 4,
                        "width": 100,
                        "height": 100,
                        "flickr_url": "http://farm1.staticflickr.com/1/1001_aa_z.jpg",
                        "date_captured": "2013-11-14 10:00:00",
                    },
                    {
                        "id": 2,
                        "license": 4,
                        "width": 100,
                        "height": 100,
                        "flickr_url": "http://farm1.staticflickr.com/1/1002_bb_z.jpg",
                        "date_captured": "2013-11-14 10:20:00",
                    },
                    {
                        "id": 3,
                        "license": 4,
                        "width": 100,
                        "height": 100,
                        "flickr_url": "http://farm1.staticflickr.com/1/1003_cc_z.jpg",
                        "date_captured": "2013-11-14 12:00:00",
                    },
                    {
                        "id": 4,
                        "license": 7,
                        "width": 100,
                        "height": 100,
                        "flickr_url": "http://farm1.staticflickr.com/1/9999_zz_z.jpg",
                        "date_captured": "2013-11-14 15:00:00",
                    },
                ],
                "annotations": [
                    {"id": 10, "image_id": 1, "category_id": 171, "area": 2000},
                    {"id": 11, "image_id": 2, "category_id": 171, "area": 2000},
                    {"id": 12, "image_id": 3, "category_id": 171, "area": 2000},
                    {"id": 13, "image_id": 4, "category_id": 171, "area": 2000},
                ],
            }
        ),
        encoding="utf-8",
    )
    config = load_dataset_sources_config(DATASET_SOURCES_PATH)
    coco_cfg = config["datasets"]["coco_stuff_164k"]
    res = audit_coco_metadata(
        [coco_json],
        class_mapping=coco_cfg["class_mapping"],
        indoor_classes=set(coco_cfg["indoor_indicator_classes"]),
        openimages_attribution_csvs=[oi_csv],
    )
    join = res["offline_attribution_join"]
    assert join["matched_images"] == 2
    assert join["license_mismatch_skipped"] == 1
    # Alice の近接撮影 2 枚（20 分差）は 1 クラスタへ束ねられる
    assert join["matched_subjects"] == 1
    assert join["matched_only_stats"]["roles"]["wall_main"]["n"] == 2
    assert join["matched_only_stats"]["roles"]["wall_main"]["subjects"] == 1
    assert join["matched_only_stats"]["roles"]["wall_main"]["nEff"] == 1.0
    # PDM 1 枚 + JOIN 2 枚（1 クラスタ）= 3 枚 / 2 subjects
    assert join["combined_with_eligible_images"] == 3
    assert join["combined_with_eligible_subjects"] == 2
    assert join["combined_with_eligible_stats"]["roles"]["wall_main"]["n"] == 3
    assert join["combined_with_eligible_stats"]["roles"]["wall_main"]["subjects"] == 2
