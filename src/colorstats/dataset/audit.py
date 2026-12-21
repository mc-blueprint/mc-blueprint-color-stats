"""既存データセットの一次実測ゲート（D15権利・帰属・被写体クラスタ・対応表検証）。"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from colorstats.schema.taxonomy import load_taxonomy
from colorstats.stats.licenses import exclusion_reasons, selected_license

ALLOWED_OPEN_LICENSES = frozenset(
    {"cc0", "pd", "pdm", "cc-by-1.0", "cc-by-2.0", "cc-by-2.5", "cc-by-3.0", "cc-by-4.0"}
)
DUMMY_STRINGS = frozenset(
    {
        "",
        "-",
        "--",
        "anonymous",
        "anon",
        "missing",
        "n/a",
        "na",
        "none",
        "null",
        "tbd",
        "unknown",
        "unspecified",
    }
)
_CC_URL_PATTERN = re.compile(
    r"^https?://creativecommons\.org/licenses/([a-z-]+)/([0-9]+\.[0-9]+)/?$"
)
_CC_ZERO_PATTERN = re.compile(
    r"^https?://creativecommons\.org/publicdomain/zero/([0-9]+\.[0-9]+)/?$"
)
_CC_PDM_PATTERN = re.compile(
    r"^https?://creativecommons\.org/publicdomain/mark/([0-9]+\.[0-9]+)/?$"
)
_FLICKR_STATIC_ID_PATTERN = re.compile(r"staticflickr\.com/(?:[^/]+/)*(\d+)_")
_FLICKR_LANDING_ID_PATTERN = re.compile(r"flickr\.com/photos/[^/]+/(\d+)(?:/|$|\?)")
_COCO_LICENSE_NAMES = {
    "attribution-noncommercial-sharealike license": "cc-by-nc-sa-2.0",
    "attribution-noncommercial license": "cc-by-nc-2.0",
    "attribution-noncommercial-noderivs license": "cc-by-nc-nd-2.0",
    "attribution license": "cc-by-2.0",
    "attribution-sharealike license": "cc-by-sa-2.0",
    "attribution-noderivs license": "cc-by-nd-2.0",
    "no known copyright restrictions": "pdm",
    "united states government work": "pd",
}


def is_missing_or_dummy(value: Any) -> bool:
    """欠落・空白のみ・ダミー文字列であればTrueを返す。"""
    if value is None:
        return True
    text = str(value).strip().casefold()
    return text in DUMMY_STRINGS


def normalize_license(value: str | None) -> str:
    """ライセンスURL・表記をD15比較用の単一識別子へ正規化する。"""
    if value is None:
        return ""
    raw = str(value).strip().lower()
    if not raw:
        return ""
    if m := _CC_URL_PATTERN.match(raw):
        return f"cc-{m.group(1)}-{m.group(2)}"
    if _CC_ZERO_PATTERN.match(raw):
        return "cc0"
    if _CC_PDM_PATTERN.match(raw):
        return "pdm"
    if raw in {"http://flickr.com/commons/usage/", "https://flickr.com/commons/usage/"}:
        return "pdm"
    if raw in {"http://www.usa.gov/copyright.shtml", "https://www.usa.gov/copyright.shtml"}:
        return "pd"
    if raw in _COCO_LICENSE_NAMES:
        return _COCO_LICENSE_NAMES[raw]
    return selected_license(raw)


def _license_url_for(normalized: str) -> str:
    if normalized == "cc0":
        return "https://creativecommons.org/publicdomain/zero/1.0/"
    if normalized == "pdm":
        return "https://creativecommons.org/publicdomain/mark/1.0/"
    if normalized == "pd":
        return "https://www.usa.gov/government-copyright"
    if normalized.startswith("cc-by-"):
        ver = normalized.removeprefix("cc-by-")
        return f"https://creativecommons.org/licenses/by/{ver}/"
    return ""


def evaluate_image_d15(record: dict[str, Any]) -> dict[str, Any]:
    """単一画像のD15適格性と帰属必須項目を検査する。ダミー補完は一切行わない。"""
    norm = normalize_license(record.get("license"))
    author = None if is_missing_or_dummy(record.get("author")) else str(record["author"]).strip()
    url = None if is_missing_or_dummy(record.get("url")) else str(record["url"]).strip()
    source_name = (
        None if is_missing_or_dummy(record.get("source")) else str(record["source"]).strip()
    )
    license_url = (
        None
        if is_missing_or_dummy(record.get("license_url"))
        else str(record["license_url"]).strip()
    )
    if not license_url and norm in ALLOWED_OPEN_LICENSES:
        license_url = _license_url_for(norm)

    attribution = (
        f"{source_name}:{author}:{norm}:{url}"
        if source_name and author and url
        else (f"{source_name}:{norm}:{url}" if norm in {"cc0", "pd", "pdm"} and url else "")
    )

    asset = {
        "license_class": "open",
        "quality": {
            "license": norm,
            "author": author,
            "license_url": license_url,
            "rights": record.get("rights", {}),
        },
    }
    source = {
        "license_class": "open",
        "license": norm,
        "url": url or "",
        "author": author,
        "attribution": attribution,
        "policy": record.get("policy", {}),
    }
    reasons = set(exclusion_reasons(asset, source, []))
    if norm not in ALLOWED_OPEN_LICENSES and "license_conditions" not in reasons:
        reasons.add("license_not_allowed")
    if norm.startswith("cc-by-") and (author is None or url is None or source_name is None):
        reasons.add("missing_attribution")
    return {
        "eligible": not reasons,
        "license": norm,
        "reasons": sorted(reasons),
    }


def is_attribution_pending(result: dict[str, Any]) -> bool:
    """ライセンス自体は許可範囲だが帰属情報欠落のみで除外された画像かを判定する。"""
    if result.get("eligible"):
        return False
    if result.get("license") not in ALLOWED_OPEN_LICENSES:
        return False
    reasons = set(result.get("reasons") or [])
    return bool(reasons) and reasons.issubset({"missing_attribution", "missing_provenance"})


def extract_flickr_photo_id(url: str | None) -> str | None:
    """Flickr の画像URLまたはランディングURLから photo_id を抽出する。"""
    if is_missing_or_dummy(url):
        return None
    text = str(url).strip()
    if m := _FLICKR_STATIC_ID_PATTERN.search(text):
        return m.group(1)
    if m := _FLICKR_LANDING_ID_PATTERN.search(text):
        return m.group(1)
    return None


def load_openimages_flickr_attributions(
    image_csv_paths: list[Path],
    *,
    target_photo_ids: set[str] | frozenset[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Open Images V7 公式 CSV から Flickr photo_id 単位の帰属メタデータを読み込む。"""
    attributions: dict[str, dict[str, str]] = {}
    for csv_path in sorted(image_csv_paths, key=lambda p: p.name):
        with csv_path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                landing = (row.get("OriginalLandingURL") or "").strip()
                orig = (row.get("OriginalURL") or "").strip()
                photo_id = extract_flickr_photo_id(landing) or extract_flickr_photo_id(orig)
                if not photo_id:
                    continue
                if target_photo_ids is not None and photo_id not in target_photo_ids:
                    continue
                if photo_id in attributions:
                    continue
                author = (row.get("Author") or "").strip()
                url = landing or orig
                lic_raw = (row.get("License") or "").strip()
                norm_lic = normalize_license(lic_raw)
                if (
                    norm_lic not in ALLOWED_OPEN_LICENSES
                    or is_missing_or_dummy(author)
                    or is_missing_or_dummy(url)
                ):
                    continue
                attributions[photo_id] = {
                    "author": author,
                    "url": url,
                    "license": norm_lic,
                    "license_url": (
                        lic_raw if lic_raw.startswith("http") else _license_url_for(norm_lic)
                    ),
                    "openimages_image_id": (row.get("ImageID") or "").strip(),
                }
    return attributions


def validate_dataset_provenance(provenance: dict[str, Any]) -> list[str]:
    """データセットアノテーションの公式ライセンスとprovenanceキー整合を検証する。"""
    errors: list[str] = []
    data_license = normalize_license(provenance.get("dataLicense"))
    if data_license not in ALLOWED_OPEN_LICENSES:
        errors.append(f"annotation_license_not_allowed:{data_license or 'missing'}")

    licenses = provenance.get("licenses") or {}
    attributions = provenance.get("attributions") or []
    if not isinstance(licenses, dict) or not isinstance(attributions, list):
        errors.append("invalid_provenance_structure")
        return errors

    attr_licenses = set()
    for idx, entry in enumerate(attributions):
        if not isinstance(entry, dict):
            errors.append(f"invalid_attribution_entry:{idx}")
            continue
        for key in ("source", "author", "license", "url"):
            if is_missing_or_dummy(entry.get(key)):
                errors.append(f"missing_attribution_field:{idx}:{key}")
        attr_lic = normalize_license(entry.get("license"))
        if attr_lic not in ALLOWED_OPEN_LICENSES:
            errors.append(f"attribution_license_not_allowed:{idx}:{attr_lic}")
        attr_licenses.add(attr_lic)

    for lic_key, count in licenses.items():
        norm_key = normalize_license(lic_key)
        if norm_key not in ALLOWED_OPEN_LICENSES:
            errors.append(f"provenance_license_not_allowed:{lic_key}")
        if count > 0 and norm_key.startswith("cc-by-") and norm_key not in attr_licenses:
            errors.append(f"missing_attribution_for_license:{lic_key}")

    if data_license.startswith("cc-by-") and data_license not in attr_licenses:
        errors.append(f"missing_annotation_attribution:{data_license}")
    return sorted(set(errors))


class _UnionFind:
    def __init__(self, items: list[str]) -> None:
        self.parent = {item: item for item in items}

    def find(self, item: str) -> str:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != root:
            nxt = self.parent[item]
            self.parent[item] = root
            item = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb


def _parse_timestamp(value: str | None) -> float | None:
    if is_missing_or_dummy(value):
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _hamming_hex(a: str, b: str) -> int | None:
    if len(a) != len(b):
        return None
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return None


def cluster_subjects(
    records: list[dict[str, Any]],
    *,
    max_time_gap_seconds: int = 3600,
    max_phash_distance: int = 6,
) -> dict[str, str]:
    """保守的被写体クラスタリング（同一SHA256、近接pHash、同一撮影者+近接時刻）。"""
    ids = sorted(str(r["image_id"]) for r in records)
    uf = _UnionFind(ids)
    by_sha: dict[str, list[str]] = defaultdict(list)
    by_author: dict[str, list[tuple[str, float | None]]] = defaultdict(list)
    phashes: list[tuple[str, str]] = []

    for rec in records:
        iid = str(rec["image_id"])
        sha = rec.get("sha256")
        if not is_missing_or_dummy(sha):
            by_sha[str(sha).strip().lower()].append(iid)
        phash = rec.get("phash")
        if not is_missing_or_dummy(phash):
            phashes.append((iid, str(phash).strip().lower()))
        author = rec.get("author")
        if not is_missing_or_dummy(author):
            norm_author = " ".join(str(author).strip().casefold().split())
            by_author[norm_author].append((iid, _parse_timestamp(rec.get("date_captured"))))

    for group in by_sha.values():
        first = group[0]
        for other in group[1:]:
            uf.union(first, other)

    for i, (id_a, hash_a) in enumerate(phashes):
        for id_b, hash_b in phashes[i + 1 :]:
            dist = _hamming_hex(hash_a, hash_b)
            if dist is not None and dist <= max_phash_distance:
                uf.union(id_a, id_b)

    for entries in by_author.values():
        dated = sorted((ts, iid) for iid, ts in entries if ts is not None)
        undated = [iid for iid, ts in entries if ts is None]
        for idx in range(len(dated) - 1):
            ts_a, id_a = dated[idx]
            ts_b, id_b = dated[idx + 1]
            if ts_b - ts_a <= max_time_gap_seconds:
                uf.union(id_a, id_b)
        if undated:
            anchor = undated[0]
            for other in undated[1:]:
                uf.union(anchor, other)
            if dated:
                uf.union(anchor, dated[0][1])

    clusters: dict[str, list[str]] = defaultdict(list)
    for iid in ids:
        clusters[uf.find(iid)].append(iid)
    mapping: dict[str, str] = {}
    for members in clusters.values():
        rep = min(members)
        for member in members:
            mapping[member] = rep
    return mapping


def summarize_role_material_stats(
    image_classes: dict[str, list[tuple[str, float]]],
    subject_map: dict[str, str],
    class_mapping: dict[str, dict[str, Any]],
    *,
    indoor_classes: set[str] | frozenset[str] = frozenset(),
    min_area_ratio: float = 0.01,
    min_subjects: int = 10,
    min_n_eff: float = 10.0,
) -> dict[str, Any]:
    """屋外フィルタ・最小面積通過後の役割/材質別 n / subjects / nEff を集計する。"""
    indoor_excluded = 0
    outdoor_images = 0
    qualified_target_images = 0
    qualified_role_or_terrain_images = 0
    qualified_building_role_images = 0
    qualified_terrain_images = 0
    area_excluded = 0
    role_clusters: dict[str, Counter[str]] = defaultdict(Counter)
    material_clusters: dict[str, Counter[str]] = defaultdict(Counter)
    role_mat_clusters: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)

    for iid in sorted(image_classes):
        entries = image_classes[iid]
        if any(cls_name in indoor_classes for cls_name, _ in entries):
            indoor_excluded += 1
            continue
        outdoor_images += 1
        sid = subject_map[iid]
        seen_roles: set[str] = set()
        seen_mats: set[str] = set()
        seen_pairs: set[tuple[str, str]] = set()
        has_target = False
        has_building_role = False
        has_terrain = False
        for cls_name, area_ratio in entries:
            if area_ratio < min_area_ratio:
                area_excluded += 1
                continue
            spec = class_mapping.get(cls_name)
            if not spec or spec.get("excluded"):
                continue
            has_target = True
            if spec.get("role"):
                has_building_role = True
            if spec.get("terrain"):
                has_terrain = True
            target_role = spec.get("role") or spec.get("terrain")
            material = spec.get("material")
            if target_role:
                seen_roles.add(target_role)
            if material:
                seen_mats.add(material)
            if target_role and material:
                seen_pairs.add((target_role, material))
        if has_target:
            qualified_target_images += 1
        if seen_roles:
            qualified_role_or_terrain_images += 1
        if has_building_role:
            qualified_building_role_images += 1
        if has_terrain:
            qualified_terrain_images += 1
        for role in seen_roles:
            role_clusters[role][sid] += 1
        for mat in seen_mats:
            material_clusters[mat][sid] += 1
        for pair in seen_pairs:
            role_mat_clusters[pair][sid] += 1

    def _metrics(counter: Counter[str]) -> dict[str, Any]:
        counts = list(counter.values())
        n = sum(counts)
        subjects = len(counts)
        sq = sum(c * c for c in counts)
        n_eff = (n * n) / sq if sq > 0 else 0.0
        return {
            "n": n,
            "subjects": subjects,
            "nEff": round(n_eff, 6),
            "gate_passed": subjects >= min_subjects and n_eff >= min_n_eff,
        }

    return {
        "evaluated_images": len(image_classes),
        "outdoor_images": outdoor_images,
        "qualified_target_images": qualified_target_images,
        "qualified_role_or_terrain_images": qualified_role_or_terrain_images,
        "qualified_building_role_images": qualified_building_role_images,
        "qualified_terrain_images": qualified_terrain_images,
        "indoor_excluded_images": indoor_excluded,
        "area_excluded_annotations": area_excluded,
        "roles": {role: _metrics(c) for role, c in sorted(role_clusters.items())},
        "materials": {mat: _metrics(c) for mat, c in sorted(material_clusters.items())},
        "role_materials": {
            f"{role}:{mat}": _metrics(c) for (role, mat), c in sorted(role_mat_clusters.items())
        },
    }


def load_dataset_sources_config(path: Path) -> dict[str, Any]:
    """dataset_sources.yaml を読み込む。"""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def validate_sources_against_taxonomy(
    config: dict[str, Any],
    taxonomy_dir: Path,
    vocabulary_path: Path | None = None,
) -> None:
    """dataset_sources.yamlとtaxonomy(0.1.0)・colorpack語彙(1.0.0)の整合性を検証する。"""
    docs = load_taxonomy(taxonomy_dir)
    if config.get("taxonomy_version") != docs["parts"]["taxonomy_version"]:
        raise ValueError("dataset_sources.yaml の taxonomy_version が一致しません")

    part_labels = {label for labels in docs["parts"]["groups"].values() for label in labels}
    terrain_labels = set(docs["terrain"]["labels"])

    role_parts: dict[str, set[str]] = {}
    materials: set[str] = set()
    if vocabulary_path is not None:
        vocab = json.loads(vocabulary_path.read_text(encoding="utf-8"))
        if config.get("vocabulary_version") != vocab["vocabularyVersion"]:
            raise ValueError("dataset_sources.yaml の vocabulary_version が一致しません")
        role_parts = {role: set(parts) for role, parts in vocab["roleParts"].items()}
        materials = set(vocab["materials"])

    for ds_name, ds in (config.get("datasets") or {}).items():
        for lic in ds.get("allowed_licenses", []):
            if normalize_license(lic) not in ALLOWED_OPEN_LICENSES:
                raise ValueError(f"{ds_name}: 未許可ライセンスが設定されています: {lic}")
        for cls_name, spec in (ds.get("class_mapping") or {}).items():
            if spec.get("excluded"):
                if is_missing_or_dummy(spec.get("exclude_reason")):
                    raise ValueError(f"{ds_name}.{cls_name}: 除外理由が未指定です")
                continue
            part = spec.get("part")
            terrain = spec.get("terrain")
            role = spec.get("role")
            material = spec.get("material")
            if part is None and terrain is None:
                raise ValueError(f"{ds_name}.{cls_name}: part と terrain の両方が未指定です")
            if part is not None and terrain is not None:
                raise ValueError(f"{ds_name}.{cls_name}: part と terrain を同時に指定できません")
            if part is not None and part not in part_labels:
                raise ValueError(f"{ds_name}.{cls_name}: 未定義の part です: {part}")
            if terrain is not None and terrain not in terrain_labels:
                raise ValueError(f"{ds_name}.{cls_name}: 未定義の terrain です: {terrain}")
            if role is not None and role_parts:
                if role not in role_parts:
                    raise ValueError(f"{ds_name}.{cls_name}: 未定義の role です: {role}")
                target = part if part is not None else terrain
                if target not in role_parts[role]:
                    raise ValueError(
                        f"{ds_name}.{cls_name}: role={role} に {target} は属しません"
                    )
            if material is not None and materials and material not in materials:
                raise ValueError(f"{ds_name}.{cls_name}: 未定義の material です: {material}")


def audit_coco_metadata(
    annotation_files: list[Path],
    *,
    class_mapping: dict[str, dict[str, Any]] | None = None,
    indoor_classes: set[str] | frozenset[str] = frozenset(),
    min_area_ratio: float = 0.01,
    openimages_attribution_csvs: list[Path] | None = None,
    attribution_lookup: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """COCO 2017 / COCO-Stuff 2017 公式 JSON を一次実測する。"""
    license_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    eligible_images: dict[str, dict[str, Any]] = {}
    attribution_pending_images: dict[str, dict[str, Any]] = {}
    pending_license_counts: Counter[str] = Counter()
    image_classes: dict[str, list[tuple[str, float]]] = defaultdict(list)
    pending_image_classes: dict[str, list[tuple[str, float]]] = defaultdict(list)
    seen_image_ids: set[str] = set()
    category_names: dict[int, str] = {}
    annotation_licenses: set[str] = set()

    for path in annotation_files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        info = payload.get("info") or {}
        if info.get("contributor"):
            annotation_licenses.add(str(info["contributor"]))
        lic_lookup = {
            lic["id"]: lic.get("url") or lic.get("name") or ""
            for lic in payload.get("licenses", [])
        }
        cats = {c["id"]: c["name"] for c in payload.get("categories", [])}
        category_names.update(cats)

        img_dims: dict[int, tuple[int, int]] = {}
        for img in payload.get("images", []):
            iid = str(img["id"])
            img_dims[img["id"]] = (int(img.get("width") or 0), int(img.get("height") or 0))
            if iid in seen_image_ids:
                continue
            seen_image_ids.add(iid)
            lic_raw = lic_lookup.get(img.get("license"), "")
            rec = {
                "image_id": iid,
                "source": "coco_flickr",
                "license": lic_raw,
                "license_url": lic_raw if str(lic_raw).startswith("http") else "",
                "author": img.get("author"),
                "url": img.get("flickr_url") or img.get("coco_url"),
                "date_captured": img.get("date_captured"),
            }
            res = evaluate_image_d15(rec)
            license_counts[res["license"] or "unknown"] += 1
            for reason in res["reasons"]:
                reason_counts[reason] += 1
            if res["eligible"]:
                eligible_images[iid] = rec
            elif is_attribution_pending(res):
                attribution_pending_images[iid] = rec
                pending_license_counts[res["license"]] += 1

        for ann in payload.get("annotations", []):
            iid = str(ann["image_id"])
            in_eligible = iid in eligible_images
            in_pending = iid in attribution_pending_images
            if not in_eligible and not in_pending:
                continue
            w, h = img_dims.get(ann["image_id"], (0, 0))
            img_area = w * h
            area = float(ann.get("area") or 0.0)
            ratio = (area / img_area) if img_area > 0 else 0.0
            cat_name = cats.get(ann["category_id"], "")
            if cat_name:
                if in_eligible:
                    image_classes[iid].append((cat_name, ratio))
                else:
                    pending_image_classes[iid].append((cat_name, ratio))

    subject_map = cluster_subjects(list(eligible_images.values()))
    pending_subject_map = cluster_subjects(list(attribution_pending_images.values()))
    combined_records = list(eligible_images.values()) + list(attribution_pending_images.values())
    combined_subject_map = cluster_subjects(combined_records)
    combined_image_classes = {**image_classes, **pending_image_classes}

    stats = (
        summarize_role_material_stats(
            image_classes,
            subject_map,
            class_mapping or {},
            indoor_classes=indoor_classes,
            min_area_ratio=min_area_ratio,
        )
        if class_mapping
        else {}
    )
    pending_only_stats = (
        summarize_role_material_stats(
            pending_image_classes,
            pending_subject_map,
            class_mapping or {},
            indoor_classes=indoor_classes,
            min_area_ratio=min_area_ratio,
        )
        if class_mapping
        else {}
    )
    combined_stats = (
        summarize_role_material_stats(
            combined_image_classes,
            combined_subject_map,
            class_mapping or {},
            indoor_classes=indoor_classes,
            min_area_ratio=min_area_ratio,
        )
        if class_mapping
        else {}
    )
    result: dict[str, Any] = {
        "dataset": "coco_stuff_164k",
        "total_images": len(seen_image_ids),
        "eligible_images": len(eligible_images),
        "eligible_subjects": len(set(subject_map.values())),
        "license_counts": dict(sorted(license_counts.items())),
        "exclusion_reason_counts": dict(sorted(reason_counts.items())),
        "distinct_categories": len(category_names),
        "stats": stats,
        "attribution_pending": {
            "candidate_images": len(attribution_pending_images),
            "license_counts": dict(sorted(pending_license_counts.items())),
            "author_clustering_available": any(
                not is_missing_or_dummy(rec.get("author")) for rec in combined_records
            ),
            "pending_only_stats": pending_only_stats,
            "combined_with_eligible_images": len(combined_records),
            "combined_with_eligible_stats": combined_stats,
        },
    }

    if openimages_attribution_csvs or attribution_lookup is not None:
        photo_id_by_iid = {
            iid: extract_flickr_photo_id(rec.get("url"))
            for iid, rec in attribution_pending_images.items()
        }
        target_pids = {pid for pid in photo_id_by_iid.values() if pid}
        lookup = (
            attribution_lookup
            if attribution_lookup is not None
            else load_openimages_flickr_attributions(
                openimages_attribution_csvs or [],
                target_photo_ids=target_pids,
            )
        )
        resolved_images: dict[str, dict[str, Any]] = {}
        resolved_image_classes: dict[str, list[tuple[str, float]]] = {}
        resolved_license_counts: Counter[str] = Counter()
        license_mismatch_count = 0

        for iid, rec in sorted(attribution_pending_images.items()):
            pid = photo_id_by_iid.get(iid)
            if not pid or pid not in lookup:
                continue
            attr = lookup[pid]
            coco_lic = normalize_license(rec.get("license"))
            attr_lic = normalize_license(attr.get("license"))
            if coco_lic != attr_lic:
                license_mismatch_count += 1
                continue
            enriched = {
                **rec,
                "author": attr["author"],
                "url": attr["url"],
                "license_url": attr.get("license_url") or rec.get("license_url") or "",
            }
            check = evaluate_image_d15(enriched)
            if check["eligible"]:
                resolved_images[iid] = enriched
                resolved_license_counts[check["license"]] += 1
                if iid in pending_image_classes:
                    resolved_image_classes[iid] = pending_image_classes[iid]

        resolved_subject_map = cluster_subjects(list(resolved_images.values()))
        joined_combined_records = list(eligible_images.values()) + list(resolved_images.values())
        joined_combined_subject_map = cluster_subjects(joined_combined_records)
        joined_combined_classes = {**image_classes, **resolved_image_classes}

        resolved_only_stats = (
            summarize_role_material_stats(
                resolved_image_classes,
                resolved_subject_map,
                class_mapping or {},
                indoor_classes=indoor_classes,
                min_area_ratio=min_area_ratio,
            )
            if class_mapping
            else {}
        )
        joined_combined_stats = (
            summarize_role_material_stats(
                joined_combined_classes,
                joined_combined_subject_map,
                class_mapping or {},
                indoor_classes=indoor_classes,
                min_area_ratio=min_area_ratio,
            )
            if class_mapping
            else {}
        )
        result["offline_attribution_join"] = {
            "source": "open_images_v7_official_csv",
            "candidate_pending_images": len(attribution_pending_images),
            "candidate_with_flickr_photo_id": len(target_pids),
            "matched_images": len(resolved_images),
            "matched_subjects": len(set(resolved_subject_map.values())),
            "license_mismatch_skipped": license_mismatch_count,
            "matched_license_counts": dict(sorted(resolved_license_counts.items())),
            "matched_only_stats": resolved_only_stats,
            "combined_with_eligible_images": len(joined_combined_records),
            "combined_with_eligible_subjects": len(set(joined_combined_subject_map.values())),
            "combined_with_eligible_stats": joined_combined_stats,
        }

    return result


def audit_openimages_metadata(
    image_csv_paths: list[Path],
    seg_csv_paths: list[Path],
    class_desc_path: Path,
    seg_classes_path: Path,
    *,
    class_mapping: dict[str, dict[str, Any]] | None = None,
    indoor_classes: set[str] | frozenset[str] = frozenset(),
    min_area_ratio: float = 0.01,
) -> dict[str, Any]:
    """Open Images V7 公式 CSV を一次実測する。"""
    with class_desc_path.open(encoding="utf-8", newline="") as stream:
        id_to_name = dict(csv.reader(stream))
    seg_class_ids = [
        line.strip()
        for line in seg_classes_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    license_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()
    eligible_images: dict[str, dict[str, Any]] = {}
    total_images = 0

    for csv_path in image_csv_paths:
        with csv_path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                total_images += 1
                iid = row["ImageID"].strip()
                rec = {
                    "image_id": iid,
                    "source": "openimages_flickr",
                    "license": row.get("License"),
                    "license_url": row.get("License"),
                    "author": row.get("Author"),
                    "url": row.get("OriginalLandingURL") or row.get("OriginalURL"),
                    "sha256": None,
                }
                res = evaluate_image_d15(rec)
                license_counts[res["license"] or "unknown"] += 1
                for reason in res["reasons"]:
                    reason_counts[reason] += 1
                if res["eligible"]:
                    eligible_images[iid] = rec

    image_classes: dict[str, list[tuple[str, float]]] = defaultdict(list)
    total_masks = 0
    for seg_path in seg_csv_paths:
        with seg_path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                total_masks += 1
                iid = row["ImageID"].strip()
                if iid not in eligible_images:
                    continue
                label_name = id_to_name.get(row["LabelName"].strip(), row["LabelName"].strip())
                bx0 = float(row["BoxXMin"])
                bx1 = float(row["BoxXMax"])
                by0 = float(row["BoxYMin"])
                by1 = float(row["BoxYMax"])
                box_area = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
                image_classes[iid].append((label_name, box_area))

    # 大規模件数のため、セグメンテーション対象画像のみで保守的クラスタリングを実行する。
    target_records = [eligible_images[iid] for iid in sorted(image_classes)]
    subject_map = cluster_subjects(target_records)
    stats = (
        summarize_role_material_stats(
            image_classes,
            subject_map,
            class_mapping or {},
            indoor_classes=indoor_classes,
            min_area_ratio=min_area_ratio,
        )
        if class_mapping
        else {}
    )
    return {
        "dataset": "open_images_v7",
        "total_images": total_images,
        "eligible_images": len(eligible_images),
        "segmented_eligible_images": len(image_classes),
        "segmented_eligible_subjects": len(set(subject_map.values())),
        "total_segmentation_masks": total_masks,
        "segmentation_class_count": len(seg_class_ids),
        "license_counts": dict(sorted(license_counts.items())),
        "exclusion_reason_counts": dict(sorted(reason_counts.items())),
        "stats": stats,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="既存データセット一次実測監査CLI")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--coco-json", type=Path, nargs="*", default=[])
    parser.add_argument("--coco-attribution-oi-csv", type=Path, nargs="*", default=[])
    parser.add_argument("--oi-images-csv", type=Path, nargs="*", default=[])
    parser.add_argument("--oi-seg-csv", type=Path, nargs="*", default=[])
    parser.add_argument("--oi-class-desc", type=Path)
    parser.add_argument("--oi-seg-classes", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    config = load_dataset_sources_config(args.config)
    results: dict[str, Any] = {
        "taxonomy_version": config.get("taxonomy_version"),
        "vocabulary_version": config.get("vocabulary_version"),
        "datasets": {},
    }
    if args.coco_json:
        ds_cfg = (config.get("datasets") or {}).get("coco_stuff_164k") or {}
        results["datasets"]["coco_stuff_164k"] = audit_coco_metadata(
            args.coco_json,
            class_mapping=ds_cfg.get("class_mapping"),
            indoor_classes=set(ds_cfg.get("indoor_indicator_classes") or []),
            min_area_ratio=float(ds_cfg.get("min_area_ratio", 0.01)),
            openimages_attribution_csvs=args.coco_attribution_oi_csv or None,
        )
    if args.oi_images_csv and args.oi_seg_csv and args.oi_class_desc and args.oi_seg_classes:
        ds_cfg = (config.get("datasets") or {}).get("open_images_v7") or {}
        results["datasets"]["open_images_v7"] = audit_openimages_metadata(
            args.oi_images_csv,
            args.oi_seg_csv,
            args.oi_class_desc,
            args.oi_seg_classes,
            class_mapping=ds_cfg.get("class_mapping"),
            indoor_classes=set(ds_cfg.get("indoor_indicator_classes") or []),
            min_area_ratio=float(ds_cfg.get("min_area_ratio", 0.01)),
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(results, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
