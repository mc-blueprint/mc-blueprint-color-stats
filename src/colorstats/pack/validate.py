"""正本スキーマ準拠の配色パックv1と配布境界・D15・停止台帳の検証器。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb
from mcblueprint.colorpack import ColorPack, parse_colorpack

from colorstats import retention
from colorstats.stats.licenses import selected_license
from colorstats.stats.snapshot import verify

ALLOWED_SOURCE_LICENSES: frozenset[str] = frozenset(
    {
        "pd",
        "pdm",
        "cc0",
        "cc-by-1.0",
        "cc-by-2.0",
        "cc-by-2.5",
        "cc-by-3.0",
        "cc-by-4.0",
    }
)
FORBIDDEN_LICENSE_TOKENS: tuple[str, ...] = ("-sa", "-nc", "-nd")
LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[\s\"'=(`])[A-Za-z]:[/\\]"),
    re.compile(r"(?:^|[\s\"'=(`])\\\\[^\\\s]+\\"),
    re.compile(r"(?:^|[\s\"'=(`])/(?:mnt|home|Users|var|tmp|private)/"),
    re.compile(r"\bfile://", re.IGNORECASE),
)
DUMMY_ATTRIBUTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bvarious\s+authors?\b", re.IGNORECASE),
    re.compile(r"\bmultiple\s+authors?\b", re.IGNORECASE),
    re.compile(r"\bunknown\s+author\b", re.IGNORECASE),
    re.compile(r"\bsynthetic-acceptance-only\b", re.IGNORECASE),
    re.compile(r"\bdummy\b", re.IGNORECASE),
)
FORBIDDEN_TEXT_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:storage_path|mask_path|cvat_zip|search_query)\b", re.IGNORECASE),
    re.compile(r"\b(?:gps|latitude|longitude)\s*[:=]", re.IGNORECASE),
)


def _check_license_eligible(raw_license: str, context: str) -> str:
    normalized = selected_license(raw_license)
    if not normalized:
        raise ValueError(f"{context}: ライセンスが空です")
    if any(token in normalized for token in FORBIDDEN_LICENSE_TOKENS):
        raise ValueError(f"{context}: D15不適格ライセンスです ({raw_license})")
    if normalized not in ALLOWED_SOURCE_LICENSES:
        raise ValueError(f"{context}: 許可されていないライセンスです ({raw_license})")
    return normalized


def validate_public_document_text(text: str, context: str = "document") -> None:
    """公開文書・JSONテキストに対してローカルパスや内部追跡情報の混入を拒否する。"""
    for pattern in LOCAL_PATH_PATTERNS:
        if pattern.search(text):
            raise ValueError(f"{context}: ローカルパスの混入を検出しました")
    for pattern in FORBIDDEN_TEXT_MARKERS:
        if pattern.search(text):
            raise ValueError(f"{context}: 内部追跡情報または禁止情報の混入を検出しました")


def _scan_value(value: Any, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path}: キーは文字列である必要があります")
            _scan_value(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_value(item, f"{path}[{idx}]")
    elif isinstance(value, str):
        validate_public_document_text(value, path)


def _validate_pack_boundaries(pack: ColorPack) -> None:
    prov = pack.provenance
    if prov["dataLicense"] != "MIT":
        raise ValueError(
            "$.provenance.dataLicense: 配布パックのdataLicenseはMITである必要があります "
            f"({prov['dataLicense']})"
        )

    for lic_key in prov["licenses"]:
        _check_license_eligible(str(lic_key), f"$.provenance.licenses.{lic_key}")

    for idx, attr in enumerate(prov["attributions"]):
        _check_license_eligible(str(attr["license"]), f"$.provenance.attributions[{idx}].license")
        for field in ("source", "author", "url"):
            text = str(attr[field])
            for pattern in DUMMY_ATTRIBUTION_PATTERNS:
                if pattern.search(text):
                    raise ValueError(
                        f"$.provenance.attributions[{idx}].{field}: "
                        f"ダミー集約文言は許可されません ({text})"
                    )

    _scan_value(prov, "$.provenance")


def validate_snapshot_for_pack(snapshot_dir: Path, expected_hash: str) -> dict[str, Any]:
    """固定snapshotの整合性・D15ライセンス適格性・モデル重みopen要件を検証する。"""
    manifest = verify(snapshot_dir, expected_hash)
    root = Path(snapshot_dir)

    with duckdb.connect(config={"threads": 1}) as db:
        for table in ("assets", "provenance", "runs"):
            db.read_parquet(str(root / f"{table}.parquet")).create_view(table)
        asset_rows = db.execute(
            "SELECT id, eligible, data FROM assets WHERE eligible ORDER BY id"
        ).fetchall()
        prov_rows = db.execute(
            "SELECT asset_id, data FROM provenance ORDER BY asset_id"
        ).fetchall()
        run_rows = db.execute(
            "SELECT id, stage, data FROM runs ORDER BY id"
        ).fetchall()

    prov_by_asset = {aid: json.loads(data) for aid, data in prov_rows}

    for aid, _, data_json in asset_rows:
        adata = json.loads(data_json)
        pdata = prov_by_asset.get(aid) or {}
        if adata.get("license_class") != "open" or pdata.get("license_class") != "open":
            raise ValueError(f"asset {aid}: 非openライセンス資産は配色パックへ含められません")
        src_lic = (adata.get("d15_license") or {}).get("source") or pdata.get("license") or ""
        normalized = _check_license_eligible(str(src_lic), f"asset {aid}")
        if normalized.startswith("cc-by-"):
            raw_author = pdata.get("author") or (adata.get("quality") or {}).get("author") or ""
            author = str(raw_author).strip()
            url = str(pdata.get("url") or "").strip()
            if not author or not url:
                raise ValueError(f"asset {aid}: CC BY 資産の個別 author/url が欠落しています")

    for rid, stage, data_json in run_rows:
        rdata = json.loads(data_json)
        if rdata.get("license_class") != "open":
            raise ValueError(f"run {rid} ({stage}): 非openの解析runが混入しています")
        params = rdata.get("parameters") or {}
        models = params.get("models") or {}
        if any((m or {}).get("license_class") != "open" for m in models.values()):
            raise ValueError(f"run {rid} ({stage}): 非openモデル重みが混入しています")
        model = params.get("model")
        if model is not None and (model or {}).get("license_class") != "open":
            raise ValueError(f"run {rid} ({stage}): 非openモデル重みが混入しています")
        if rdata.get("weights_hash") and not models and model is None:
            raise ValueError(f"run {rid} ({stage}): モデル重みのライセンス根拠が欠落しています")

    return manifest


def validate_colorpack_json(
    text: str,
    *,
    session: Any = None,
    selection: Mapping[str, Any] | None = None,
) -> ColorPack:
    """JSON文字列を正本parse_colorpack・配布境界・停止台帳（DB接続時）で検証する。"""
    pack = parse_colorpack(text)
    _validate_pack_boundaries(pack)
    if session is not None:
        if selection is None:
            raise ValueError("DB停止台帳照合にはselectionが必要です")
        retention.lock(session)
        retention.check_selection(session, selection)
    return pack


def validate_colorpack_payload(
    payload: Mapping[str, Any],
    *,
    session: Any = None,
    selection: Mapping[str, Any] | None = None,
) -> ColorPack:
    """辞書形式の配色パック候補を正本検証・配布境界・停止台帳で検証する。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return validate_colorpack_json(text, session=session, selection=selection)
