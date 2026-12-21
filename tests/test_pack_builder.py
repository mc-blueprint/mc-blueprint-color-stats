"""配色パックv1ビルダー・DATA_LICENSE・正本parse_colorpack検証・配布境界のテスト。"""

from __future__ import annotations

import copy
import hashlib
import math
import subprocess
import uuid
from pathlib import Path
from typing import Any

import duckdb
import pytest
from mcblueprint.colorpack import parse_colorpack
from mcblueprint.errors import BlueprintError

from colorstats.pack import (
    build_colorpack,
    generate_data_license,
    validate_colorpack_json,
    validate_colorpack_payload,
    validate_public_document_text,
)
from colorstats.pack.cli import build_and_write_pack, main, resolve_git_commit
from colorstats.pack_boundary import validate_colorpack_boundary
from colorstats.stats.snapshot import TABLES, canonical, digest

DUMMY_COMMIT = "a" * 40


def _write_synthetic_snapshot(
    root: Path,
    *,
    num_subjects: int = 12,
    inject_bad_license: str | None = None,
    inject_non_open_model: bool = False,
    missing_cc_by_author: bool = False,
) -> tuple[Path, str]:
    """テスト用の検証済み固定snapshot（Parquet + manifest.json）を生成する。"""
    root.mkdir(parents=True, exist_ok=True)
    tables_data: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLES}
    selection_assets: list[dict[str, str]] = []

    for idx in range(num_subjects):
        aid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"asset-{idx}"))
        sid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"subject-{idx}"))
        src_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"source-{idx}"))
        run_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"run-{idx}"))
        selection_assets.append({"asset_id": aid})

        if inject_bad_license and idx == 0:
            lic = inject_bad_license
            author: str | None = "Bad License Author"
            url = f"https://www.flickr.com/photos/bad/{idx}"
        elif idx % 2 == 0:
            lic = "cc-by-2.0"
            author = "" if (missing_cc_by_author and idx == 0) else f"Photographer {idx:02d}"
            url = f"https://www.flickr.com/photos/user{idx:02d}/{1000 + idx}"
        else:
            lic = "pdm"
            author = None
            url = f"https://example.org/pdm/{idx}"

        tables_data["assets"].append(
            {
                "id": aid,
                "sha256": hashlib.sha256(f"img-{idx}".encode()).hexdigest(),
                "domain": "real_building",
                "subject_id": sid,
                "representative_id": aid,
                "eligible": True,
                "reasons": [],
                "data": {
                    "id": aid,
                    "domain": "real_building",
                    "license_class": "open",
                    "scene_attributes": {},
                    "subject": {"id": sid, "scene_attributes": {}},
                    "d15_license": {"asset": lic, "source": lic},
                    "quality": {"author": author} if author else {},
                },
                "rights_eligible": True,
                "analysis_available": True,
            }
        )
        tables_data["provenance"].append(
            {
                "asset_id": aid,
                "source_id": src_id,
                "data": {
                    "id": src_id,
                    "site": "coco_stuff_164k",
                    "license": lic,
                    "license_class": "open",
                    "author": author,
                    "url": url,
                    "policy": {
                        "dataset": "coco_stuff_164k",
                        "annotation_license": "cc-by-4.0",
                        "attribution_source": "open_images_v7_offline_join"
                        if lic.startswith("cc-by-")
                        else "coco_native",
                    },
                },
            }
        )

        run_params: dict[str, Any] = {"payload": {"method": "dataset-mask-v1"}}
        weights_hash = None
        if inject_non_open_model and idx == 0:
            run_params["models"] = {"seg": {"license_class": "nc"}}
            weights_hash = "b" * 64
        tables_data["runs"].append(
            {
                "id": run_id,
                "stage": "segment",
                "data": {
                    "id": run_id,
                    "stage": "segment",
                    "license_class": "open",
                    "model_name": "dataset-mask-v1",
                    "weights_hash": weights_hash,
                    "parameters": run_params,
                },
            }
        )

        # wall_main: 全12件（有彩色）
        wall_l = 0.45 + 0.02 * (idx % 5)
        wall_a = 0.08 + 0.01 * (idx % 3)
        wall_b = 0.06 + 0.01 * (idx % 4)
        tables_data["groups"].append(
            {
                "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"grp-wall-{idx}")),
                "asset_id": aid,
                "run_id": run_id,
                "role": "real_building/wall_main",
                "eligible": True,
                "data": {
                    "area_ratio": 0.30,
                    "observations": [{"observed_oklab": {"dominant": [wall_l, wall_a, wall_b]}}],
                },
                "quality_eligible": True,
                "reasons": [],
            }
        )

        # roof: 10件（idx < 10、有彩色）→ palette & relation(wall_main->roof) ともに通過
        if idx < 10:
            roof_l = 0.35 + 0.01 * (idx % 4)
            roof_a = -0.05 - 0.01 * (idx % 3)
            roof_b = 0.07 + 0.01 * (idx % 2)
            tables_data["groups"].append(
                {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"grp-roof-{idx}")),
                    "asset_id": aid,
                    "run_id": run_id,
                    "role": "real_building/roof",
                    "eligible": True,
                    "data": {
                        "area_ratio": 0.20,
                        "observations": [
                            {"observed_oklab": {"dominant": [roof_l, roof_a, roof_b]}}
                        ],
                    },
                    "quality_eligible": True,
                    "reasons": [],
                }
            )

        # path: 10件（idx < 10）だが、idx >= 6 は無彩色（chroma <= 0.02）
        # → palette は通過するが relation(wall_main->path) は有彩色6件でゲート未達除外
        if idx < 10:
            path_a = 0.05 if idx < 6 else 0.001
            path_b = 0.04 if idx < 6 else 0.001
            tables_data["groups"].append(
                {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"grp-path-{idx}")),
                    "asset_id": aid,
                    "run_id": run_id,
                    "role": "real_building/path",
                    "eligible": True,
                    "data": {
                        "area_ratio": 0.15,
                        "observations": [{"observed_oklab": {"dominant": [0.55, path_a, path_b]}}],
                    },
                    "quality_eligible": True,
                    "reasons": [],
                }
            )

        # floor: 5件のみ（ゲート未達で除外されるべき）
        if idx < 5:
            tables_data["groups"].append(
                {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"grp-floor-{idx}")),
                    "asset_id": aid,
                    "run_id": run_id,
                    "role": "real_building/floor",
                    "eligible": True,
                    "data": {
                        "area_ratio": 0.10,
                        "observations": [{"observed_oklab": {"dominant": [0.60, 0.03, 0.04]}}],
                    },
                    "quality_eligible": True,
                    "reasons": [],
                }
            )

        # regions: wall_main に brick (12件), stone (10件), wood (4件→未達除外)
        tables_data["regions"].append(
            {
                "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"reg-brick-{idx}")),
                "asset_id": aid,
                "run_id": run_id,
                "label": "wall_main",
                "data": {
                    "area_ratio": 0.20,
                    "terrain_attributes": {"role": "wall_main", "material": "brick"},
                },
            }
        )
        if idx < 10:
            tables_data["regions"].append(
                {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"reg-stone-{idx}")),
                    "asset_id": aid,
                    "run_id": run_id,
                    "label": "wall_main",
                    "data": {
                        "area_ratio": 0.10,
                        "terrain_attributes": {"role": "wall_main", "material": "stone"},
                    },
                }
            )
        if idx < 4:
            tables_data["regions"].append(
                {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"reg-wood-{idx}")),
                    "asset_id": aid,
                    "run_id": run_id,
                    "label": "wall_main",
                    "data": {
                        "area_ratio": 0.05,
                        "terrain_attributes": {"role": "wall_main", "material": "wood"},
                    },
                }
            )

    files_meta: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {
        "assets": num_subjects,
        "representatives": num_subjects,
        "confirmed_subjects": num_subjects,
    }
    with duckdb.connect(config={"threads": 1}) as db:
        for table, schema in TABLES.items():
            db.execute(f"CREATE TABLE {table} ({schema})")
            rows = tables_data[table]
            if rows:
                jsonl = root / f".{table}.jsonl"
                jsonl.write_text(
                    "\n".join(canonical(r) for r in rows) + "\n",
                    encoding="utf-8",
                )
                cols = {r[0]: r[1] for r in db.execute(f"DESCRIBE {table}").fetchall()}
                db.read_json(
                    str(jsonl), columns=cols, format="newline_delimited"
                ).insert_into(table)
                jsonl.unlink()
            out_path = root / f"{table}.parquet"
            db.execute(
                f"COPY (SELECT * FROM {table} ORDER BY ALL) TO ? (FORMAT PARQUET)",
                [str(out_path)],
            )
            sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
            files_meta[out_path.name] = {"sha256": sha, "rows": len(rows)}
            counts[f"{table}_rows"] = len(rows)

    manifest: dict[str, Any] = {
        "format_version": 2,
        "gate_version": "D15-v2",
        "access_scope": "internal",
        "code_version": "test-v1",
        "taxonomy_version": "0.1.0",
        "selection": {"taxonomy_version": "0.1.0", "assets": selection_assets},
        "selection_hash": digest(selection_assets),
        "quality": {},
        "config_hash": digest({}),
        "transaction": {"isolation": "repeatable read", "read_only": "on"},
        "counts": counts,
        "exclusions": {},
        "files": files_meta,
        "duckdb_version": duckdb.__version__,
        "input_run_ids": [],
    }
    snapshot_id = digest(manifest)
    manifest["snapshot_id"] = snapshot_id
    (root / "manifest.json").write_text(canonical(manifest) + "\n", encoding="utf-8")
    return root, snapshot_id


def test_正本スキーマ準拠の配色パックv1と直接支持ゲートとDATA_LICENSEを生成する(tmp_path):
    snap_dir, snap_id = _write_synthetic_snapshot(tmp_path / "snap")
    result = build_colorpack(snap_dir, snap_id, commit_sha=DUMMY_COMMIT)
    pack = result.pack

    # 正本 parse_colorpack 通過
    parsed = parse_colorpack(result.pack_json)
    assert parsed.format_version == 1
    assert parsed.pack_version == "1.0.0"
    assert parsed.taxonomy_version == "0.1.0"
    assert parsed.vocabulary_version == "1.0.0"

    # palettePrior: wall_main(12), roof(10), path(10) が採用、floor(5) は未達除外
    palette_roles = pack["palettePrior"][0]["roles"]
    assert set(palette_roles.keys()) == {"wall_main", "roof", "path"}
    assert "floor" not in palette_roles
    assert palette_roles["wall_main"]["subjects"] == 12

    # materialPrior: wall_main は brick(12) と stone(10) のみ採用し再正規化（wood/plaster非混入）
    mat_roles = pack["materialPrior"][0]["roles"]
    assert set(mat_roles.keys()) == {"wall_main"}
    wall_mats = mat_roles["wall_main"]
    assert set(wall_mats.keys()) == {"brick", "stone"}
    assert "wood" not in wall_mats
    assert "plaster" not in wall_mats
    assert math.isclose(math.fsum(wall_mats.values()), 1.0, abs_tol=1e-6)
    assert all(v > 0.0 for v in wall_mats.values())
    # 混在境界の厳密な再正規化比率確認:
    # idx 0..3: brick=0.20, stone=0.10, wood=0.05 (合計0.35) -> brick=4/7, stone=2/7
    # idx 4..9: brick=0.20, stone=0.10 (合計0.30) -> brick=2/3, stone=1/3
    # idx 10..11: brick=0.20 -> brick=1.0, stone=0.0
    expected_brick_raw = (4 * (4 / 7) + 6 * (2 / 3) + 2 * 1.0) / 12
    expected_stone_raw = (4 * (2 / 7) + 6 * (1 / 3)) / 12
    expected_total = expected_brick_raw + expected_stone_raw
    assert math.isclose(wall_mats["brick"], expected_brick_raw / expected_total, abs_tol=1e-6)
    assert math.isclose(wall_mats["stone"], expected_stone_raw / expected_total, abs_tol=1e-6)

    # relationRule: wall_main->roof は全体10・有彩色10で採用、wall_main->path は有彩色6で除外
    pairs = [tuple(r["pair"]) for r in pack["relationRule"]]
    assert pairs == [("wall_main", "roof")]
    assert pack["accentRule"] == []

    # provenance: MIT, inputs/subjects, 個別 CC BY 2.0 6件 + データセット注釈 CC BY 4.0 3件 = 9件
    prov = pack["provenance"]
    assert prov["dataLicense"] == "MIT"
    assert prov["inputs"] == 12
    assert prov["subjects"] == 12
    assert prov["licenses"] == {"cc-by-2.0": 6, "cc-by-4.0": 0, "pdm": 6}
    assert len(prov["attributions"]) == 9
    assert all(a["license"] in prov["licenses"] for a in prov["attributions"])
    assert sum(1 for a in prov["attributions"] if a["license"] == "cc-by-2.0") == 6
    assert sum(1 for a in prov["attributions"] if a["license"] == "cc-by-4.0") == 3
    assert prov["snapshot"] == {"id": snap_id, "sha256": snap_id}
    assert prov["generator"]["commit"] == DUMMY_COMMIT

    # DATA_LICENSE の内容確認（count > 0 の画像ライセンスのみ表示し cc-by-4.0: 0 を混在させない）
    license_text = generate_data_license(pack)
    assert "MIT License" in license_text
    assert "NOT licensed under the MIT License" in license_text
    assert "  - cc-by-2.0: 6" in license_text
    assert "  - pdm: 6" in license_text
    assert "cc-by-4.0: 0" not in license_text
    assert "COCO Consortium" in license_text
    assert "Open Images V7" in license_text
    assert "Photographer 00" in license_text


def test_2回生成のバイト完全一致とsha256マニフェストを検証する(tmp_path):
    snap_dir, snap_id = _write_synthetic_snapshot(tmp_path / "snap")
    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"

    m1 = build_and_write_pack(snap_dir, snap_id, out1, commit_sha=DUMMY_COMMIT)
    m2 = build_and_write_pack(snap_dir, snap_id, out2, commit_sha=DUMMY_COMMIT)

    assert m1 == m2
    for fname in (
        "colorpack.json",
        "DATA_LICENSE",
        "support-report.json",
        "support-report.md",
        "sha256-manifest.json",
    ):
        b1 = (out1 / fname).read_bytes()
        b2 = (out2 / fname).read_bytes()
        assert b1 == b2
        assert b"\r\n" not in b1


@pytest.mark.parametrize("bad_license", ["cc-by-sa-2.0", "cc-by-nc-2.0", "cc-by-nd-2.0"])
def test_D15不適格ライセンス混入を拒否する(tmp_path, bad_license):
    snap_dir, snap_id = _write_synthetic_snapshot(
        tmp_path / f"snap_{bad_license}",
        inject_bad_license=bad_license,
    )
    with pytest.raises(ValueError, match="D15不適格ライセンス"):
        build_colorpack(snap_dir, snap_id, commit_sha=DUMMY_COMMIT)


def test_非openモデル重み混入を拒否する(tmp_path):
    snap_dir, snap_id = _write_synthetic_snapshot(
        tmp_path / "snap_nc_model",
        inject_non_open_model=True,
    )
    with pytest.raises(ValueError, match="非openモデル重み"):
        build_colorpack(snap_dir, snap_id, commit_sha=DUMMY_COMMIT)


def test_CC_BY個別帰属欠落を拒否する(tmp_path):
    snap_dir, snap_id = _write_synthetic_snapshot(
        tmp_path / "snap_no_author",
        missing_cc_by_author=True,
    )
    with pytest.raises(ValueError, match="author/url"):
        build_colorpack(snap_dir, snap_id, commit_sha=DUMMY_COMMIT)


def test_配布境界違反と正本スキーマ違反を拒否する(tmp_path):
    snap_dir, snap_id = _write_synthetic_snapshot(tmp_path / "snap")
    result = build_colorpack(snap_dir, snap_id, commit_sha=DUMMY_COMMIT)
    base = result.pack

    # 1. ローカルパス・ホームパス混入（Windows / macOS / Linux / file://）
    for leaked_path in (
        "C:/Users/alice/private/image.jpg",
        "/Users/alice/private/image.jpg",
        "/home/alice/private/image.jpg",
        "file:///mnt/data/image.jpg",
    ):
        bad_path = copy.deepcopy(base)
        bad_path["provenance"]["attributions"][0]["url"] = leaked_path
        with pytest.raises(ValueError, match="ローカルパス"):
            validate_colorpack_payload(bad_path)

    # 2. ダミー集約文言混入
    bad_dummy = copy.deepcopy(base)
    bad_dummy["provenance"]["attributions"][0]["author"] = "Various Authors"
    with pytest.raises(ValueError, match="ダミー集約文言"):
        validate_colorpack_payload(bad_dummy)

    # 3. 撮影座標マーカー混入
    bad_gps = copy.deepcopy(base)
    bad_gps["provenance"]["attributions"][0]["source"] = "gps:35.68,139.76"
    with pytest.raises(ValueError, match="内部追跡情報"):
        validate_colorpack_payload(bad_gps)

    # 4. 正本 parse_colorpack: 重複キー JSON を拒否
    dup_json = result.pack_json.replace(
        '"formatVersion": 1,', '"formatVersion": 1, "formatVersion": 1,'
    )
    with pytest.raises(BlueprintError, match="重複"):
        validate_colorpack_json(dup_json)

    # 5. 正本 parse_colorpack: 5分位点逆転を拒否
    bad_q = copy.deepcopy(base)
    bad_q["palettePrior"][0]["roles"]["wall_main"]["oklab"]["L"] = [0.5, 0.4, 0.5, 0.6, 0.7]
    with pytest.raises(BlueprintError, match="非減少順"):
        validate_colorpack_boundary(bad_q)

    # 6. 正本 parse_colorpack: dh.origin == pi を拒否
    bad_dh = copy.deepcopy(base)
    bad_dh["relationRule"][0]["dh"]["origin"] = math.pi
    with pytest.raises(BlueprintError):
        validate_colorpack_boundary(bad_dh)


def test_公開文書テキストの境界スキャンと書込み前拒否を検証する(tmp_path, monkeypatch):
    # 通常の著者名・URLでは誤爆しない
    validate_public_document_text(
        "Author: Alberto Varela | URL: https://www.flickr.com/photos/artberri/4255938003\n",
        "DATA_LICENSE",
    )
    with pytest.raises(ValueError, match="ローカルパス"):
        validate_public_document_text("path: C:\\Users\\alice\\secret.png", "DATA_LICENSE")
    with pytest.raises(ValueError, match="内部追跡情報"):
        validate_public_document_text("storage_path=/data/a.png", "support-report.md")

    # build_and_write_pack は生成文書に境界違反があるとファイル書込み前に失敗する
    snap_dir, snap_id = _write_synthetic_snapshot(tmp_path / "snap")
    out_dir = tmp_path / "out_blocked"
    monkeypatch.setattr(
        "colorstats.pack.cli.generate_data_license",
        lambda _pack: "leaked /home/alice/private.jpg\n",
    )
    with pytest.raises(ValueError, match="DATA_LICENSE"):
        build_and_write_pack(snap_dir, snap_id, out_dir, commit_sha=DUMMY_COMMIT)
    assert not out_dir.exists()


def test_DB停止台帳照合はロック内で実行し停止資産を拒否する(tmp_path, monkeypatch):
    snap_dir, snap_id = _write_synthetic_snapshot(tmp_path / "snap")
    calls: list[str] = []

    def fake_lock(session):
        calls.append("lock")

    def fake_check_selection(session, selection):
        calls.append("check_selection")
        raise PermissionError("削除台帳に登録済みの入力です")

    monkeypatch.setattr("colorstats.pack.validate.retention.lock", fake_lock)
    monkeypatch.setattr("colorstats.pack.validate.retention.check_selection", fake_check_selection)

    with pytest.raises(PermissionError, match="削除台帳"):
        build_colorpack(snap_dir, snap_id, commit_sha=DUMMY_COMMIT, session=object())

    assert calls == ["lock", "check_selection"]


def test_CLIのGit確定commit解決はクリーンHEADのみ許可し任意SHA上書きを受け付けない(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    # クリーンツリーでは HEAD を返す
    head = resolve_git_commit(repo)
    assert len(head) == 40

    # 未コミット変更があると拒否
    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未コミット変更"):
        resolve_git_commit(repo)

    # CLI は --commit-sha による任意 SHA 上書きを受け付けない
    with pytest.raises(SystemExit):
        main(
            [
                "--snapshot",
                str(tmp_path),
                "--snapshot-id",
                "0" * 64,
                "--output-dir",
                str(tmp_path / "out"),
                "--commit-sha",
                DUMMY_COMMIT,
            ]
        )
