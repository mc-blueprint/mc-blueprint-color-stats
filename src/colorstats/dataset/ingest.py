"""COCO-Stuff 164K（+ Open Images V7 オフライン帰属照合）の取込みアダプターとCLI。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import imagehash
import numpy as np
from PIL import Image, ImageDraw
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from colorstats.analyze import color as color_stage
from colorstats.dataset.audit import (
    cluster_subjects,
    evaluate_image_d15,
    extract_flickr_photo_id,
    is_attribution_pending,
    load_dataset_sources_config,
    load_openimages_flickr_attributions,
    normalize_license,
)
from colorstats.queue.core import Claim
from colorstats.retention import check_acquisition
from colorstats.schema.models import (
    Asset,
    Job,
    ProcessingRun,
    ProcessingRunInput,
    Region,
    Source,
    Subject,
)

DATASET_NAMESPACE = uuid.UUID("c0c057ff-164a-4b10-9e10-000000000190")
MODEL_NAME = "dataset-mask-v1"
PREP_MODEL_NAME = "dataset-prep-v1"
CODE_VERSION = "issue-190-ingest-v1"


def decode_coco_rle_counts(counts: str) -> list[int]:
    """COCO 圧縮 RLE 文字列（LEB128 差分符号化）を非圧縮ラン長配列へ復元する。"""
    result: list[int] = []
    p = 0
    n = len(counts)
    while p < n:
        x = 0
        k = 0
        more = True
        while more:
            if p >= n:
                raise ValueError("COCO圧縮RLEが途中で終端しています")
            c = ord(counts[p]) - 48
            x |= (c & 0x1F) << (5 * k)
            more = bool(c & 0x20)
            p += 1
            k += 1
            if not more and (c & 0x10):
                x |= -1 << (5 * k)
        if len(result) > 2:
            x += result[-2]
        result.append(x)
    return result


def decode_coco_segmentation(segmentation: Any, width: int, height: int) -> np.ndarray:
    """COCO の polygon または RLE（圧縮・非圧縮）を (height, width) bool マスクへ展開する。"""
    if width <= 0 or height <= 0:
        raise ValueError("画像寸法は正整数である必要があります")
    if isinstance(segmentation, list):
        canvas = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(canvas)
        for poly in segmentation:
            if not isinstance(poly, list) or len(poly) < 6 or len(poly) % 2 != 0:
                continue
            points = [(float(poly[i]), float(poly[i + 1])) for i in range(0, len(poly), 2)]
            draw.polygon(points, fill=255)
        return np.asarray(canvas, dtype=np.uint8) != 0
    if isinstance(segmentation, dict) and "size" in segmentation and "counts" in segmentation:
        h, w = int(segmentation["size"][0]), int(segmentation["size"][1])
        if (w, h) != (width, height):
            raise ValueError(f"RLE寸法({w}x{h})が画像寸法({width}x{height})と一致しません")
        raw_counts = segmentation["counts"]
        counts = decode_coco_rle_counts(raw_counts) if isinstance(raw_counts, str) else list(
            raw_counts
        )
        total = h * w
        flat = np.zeros(total, dtype=np.bool_)
        pos = 0
        val = False
        for run_len in counts:
            run_int = int(run_len)
            if run_int < 0 or pos + run_int > total:
                raise ValueError("RLEラン長が画像画素数を超過または負値です")
            if val and run_int > 0:
                flat[pos : pos + run_int] = True
            pos += run_int
            val = not val
        return flat.reshape((h, w), order="F")
    raise ValueError("未対応のCOCO segmentation形式です")


def _sort_image_id(image_id: str) -> tuple[int, int | str]:
    if image_id.isdigit():
        return (0, int(image_id))
    return (1, image_id)


def _mask_bbox(mask: np.ndarray) -> list[int]:
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        raise ValueError("空マスクのbboxは計算できません")
    return [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]


def _has_valid_color_pixels(image: Image.Image, mask: np.ndarray) -> bool:
    rgba = np.asarray(image.convert("RGBA"))
    rgb = rgba[:, :, :3]
    valid = (
        (rgba[:, :, 3] == 255)
        & ~np.all(rgb <= color_stage.BLACK_MAX, axis=2)
        & ~np.all(rgb >= color_stage.WHITE_MIN, axis=2)
        & mask
    )
    return bool(valid.any())


def _compute_image_hashes(path: Path) -> tuple[str, str, int, int]:
    with path.open("rb") as stream:
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    with Image.open(path) as img:
        width, height = img.size
        phash = str(imagehash.phash(img.convert("RGB")))
    return sha256, phash, width, height


def select_coco_candidates(
    annotation_files: list[Path],
    dataset_config: dict[str, Any],
    *,
    openimages_attribution_csvs: list[Path] | None = None,
    attribution_lookup: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """COCO-Stuff 164K 公式 JSON と Open Images 帰属照合から屋外適格候補を決定的に選別する。"""
    class_mapping: dict[str, dict[str, Any]] = dataset_config.get("class_mapping") or {}
    indoor_classes = set(dataset_config.get("indoor_indicator_classes") or [])
    min_area_ratio = float(dataset_config.get("min_area_ratio", 0.01))

    images_meta: dict[str, dict[str, Any]] = {}
    eligible_meta: dict[str, dict[str, Any]] = {}
    pending_meta: dict[str, dict[str, Any]] = {}
    exclusion_counts: Counter[str] = Counter()
    all_annotations: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for path in sorted(annotation_files, key=lambda p: p.name):
        payload = json.loads(path.read_text(encoding="utf-8"))
        lic_lookup = {
            lic["id"]: lic.get("url") or lic.get("name") or ""
            for lic in payload.get("licenses", [])
        }
        cats = {c["id"]: c["name"] for c in payload.get("categories", [])}

        for img in payload.get("images", []):
            iid = str(img["id"])
            if iid not in images_meta:
                lic_raw = lic_lookup.get(img.get("license"), "")
                rec = {
                    "image_id": iid,
                    "file_name": img.get("file_name") or f"{iid.zfill(12)}.jpg",
                    "width": int(img.get("width") or 0),
                    "height": int(img.get("height") or 0),
                    "coco_url": img.get("coco_url") or "",
                    "flickr_url": img.get("flickr_url") or "",
                    "source": "coco_flickr",
                    "license": lic_raw,
                    "license_url": lic_raw if str(lic_raw).startswith("http") else "",
                    "author": img.get("author"),
                    "url": img.get("flickr_url") or img.get("coco_url") or "",
                    "date_captured": img.get("date_captured"),
                    "attribution_source": "coco_native",
                }
                images_meta[iid] = rec
                res = evaluate_image_d15(rec)
                if res["eligible"]:
                    eligible_meta[iid] = {**rec, "license": res["license"]}
                elif is_attribution_pending(res):
                    pending_meta[iid] = {**rec, "license": res["license"]}
                else:
                    for reason in res["reasons"]:
                        exclusion_counts[reason] += 1

        for ann in payload.get("annotations", []):
            iid = str(ann["image_id"])
            cat_name = cats.get(ann["category_id"], "")
            if not cat_name:
                continue
            all_annotations[iid].append(
                {
                    "id": ann.get("id"),
                    "category": cat_name,
                    "area": float(ann.get("area") or 0.0),
                    "segmentation": ann.get("segmentation"),
                }
            )

    if openimages_attribution_csvs or attribution_lookup is not None:
        photo_id_by_iid = {
            iid: extract_flickr_photo_id(rec.get("url"))
            for iid, rec in pending_meta.items()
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
        for iid, rec in sorted(pending_meta.items(), key=lambda item: _sort_image_id(item[0])):
            pid = photo_id_by_iid.get(iid)
            if not pid or pid not in lookup:
                exclusion_counts["missing_attribution"] += 1
                continue
            attr = lookup[pid]
            if normalize_license(rec.get("license")) != normalize_license(attr.get("license")):
                exclusion_counts["attribution_license_mismatch"] += 1
                continue
            enriched = {
                **rec,
                "author": attr["author"],
                "url": attr["url"],
                "license_url": attr.get("license_url") or rec.get("license_url") or "",
                "openimages_image_id": attr.get("openimages_image_id", ""),
                "flickr_photo_id": pid,
                "attribution_source": "open_images_v7_offline_join",
            }
            check = evaluate_image_d15(enriched)
            if check["eligible"]:
                eligible_meta[iid] = {**enriched, "license": check["license"]}
            else:
                for reason in check["reasons"]:
                    exclusion_counts[reason] += 1
    else:
        exclusion_counts["missing_attribution"] += len(pending_meta)

    selected_candidates: list[dict[str, Any]] = []
    indoor_excluded = 0
    no_target_excluded = 0

    for iid in sorted(eligible_meta, key=_sort_image_id):
        rec = eligible_meta[iid]
        anns = all_annotations.get(iid, [])
        if any(ann["category"] in indoor_classes for ann in anns):
            indoor_excluded += 1
            continue
        img_area = rec["width"] * rec["height"]
        target_anns: list[dict[str, Any]] = []
        person_anns: list[dict[str, Any]] = []
        for ann in anns:
            cat = ann["category"]
            if cat == "person":
                if ann.get("segmentation") is not None:
                    person_anns.append(ann)
                continue
            ratio = (ann["area"] / img_area) if img_area > 0 else 0.0
            if ratio < min_area_ratio:
                continue
            spec = class_mapping.get(cat)
            if not spec or spec.get("excluded"):
                continue
            if spec.get("part") is None and spec.get("terrain") is None:
                continue
            target_anns.append({**ann, "spec": spec, "area_ratio": ratio})
        if not target_anns:
            no_target_excluded += 1
            continue
        selected_candidates.append(
            {
                **rec,
                "target_annotations": target_anns,
                "person_annotations": person_anns,
            }
        )

    exclusion_counts["indoor_excluded"] += indoor_excluded
    exclusion_counts["no_target_after_area_filter"] += no_target_excluded
    return {
        "total_images": len(images_meta),
        "d15_eligible_images": len(eligible_meta),
        "selected_candidates": selected_candidates,
        "exclusions": dict(sorted(exclusion_counts.items())),
    }


def _resolve_image_path(
    candidate: dict[str, Any],
    image_dirs: list[Path],
    image_paths: dict[str, Path] | None = None,
) -> Path | None:
    iid = candidate["image_id"]
    if image_paths and iid in image_paths:
        path = Path(image_paths[iid])
        return path if path.is_file() else None
    file_name = candidate["file_name"]
    for root in image_dirs:
        direct = root / file_name
        if direct.is_file():
            return direct
        for sub in ("train2017", "val2017"):
            nested = root / sub / file_name
            if nested.is_file():
                return nested
    return None


def _is_stopped_in_list(
    candidate: dict[str, Any],
    stopped_urls: set[str],
) -> bool:
    for key in ("url", "flickr_url", "coco_url"):
        val = (candidate.get(key) or "").strip()
        if val and val in stopped_urls:
            return True
    return False


def prepare_dataset_records(
    candidates: list[dict[str, Any]],
    *,
    image_dirs: list[Path],
    output_dir: Path,
    dataset_config: dict[str, Any],
    dataset_name: str = "coco_stuff_164k",
    image_paths: dict[str, Path] | None = None,
    stopped_urls: set[str] | None = None,
    session: Session | None = None,
    max_time_gap_seconds: int = 3600,
    max_phash_distance: int = 6,
) -> dict[str, Any]:
    """ローカル画像・PNGマスク・SHA256重複除外・被写体クラスタ・停止照合を確定する。"""
    min_area_ratio = float(dataset_config.get("min_area_ratio", 0.01))
    masks_root = output_dir / "masks"
    colors_root = output_dir / "colors"
    masks_root.mkdir(parents=True, exist_ok=True)
    colors_root.mkdir(parents=True, exist_ok=True)

    stopped_set = set(stopped_urls or ())
    exclusions: Counter[str] = Counter()
    hashed_items: list[dict[str, Any]] = []
    seen_sha: dict[str, str] = {}

    for cand in sorted(candidates, key=lambda c: _sort_image_id(str(c["image_id"]))):
        iid = str(cand["image_id"])
        source_url = cand["url"]
        original_url = cand.get("coco_url") or cand.get("flickr_url") or source_url
        if _is_stopped_in_list(cand, stopped_set):
            exclusions["retention_stop"] += 1
            continue
        if session is not None:
            try:
                check_acquisition(session, dataset_name, source_url, original_url)
            except PermissionError:
                exclusions["retention_stop"] += 1
                continue
        img_path = _resolve_image_path(cand, image_dirs, image_paths)
        if img_path is None:
            exclusions["missing_image_file"] += 1
            continue
        sha256, phash, width, height = _compute_image_hashes(img_path)
        if sha256 in seen_sha:
            exclusions["sha256_duplicate"] += 1
            continue
        seen_sha[sha256] = iid
        hashed_items.append(
            {
                **cand,
                "storage_path": str(img_path.resolve()),
                "sha256": sha256,
                "phash": phash,
                "width": width,
                "height": height,
            }
        )

    subject_map = cluster_subjects(
        hashed_items,
        max_time_gap_seconds=max_time_gap_seconds,
        max_phash_distance=max_phash_distance,
    )

    prepared_records: list[dict[str, Any]] = []
    for item in hashed_items:
        iid = str(item["image_id"])
        width, height = item["width"], item["height"]
        img_path = Path(item["storage_path"])
        with Image.open(img_path) as image:
            person_mask: np.ndarray | None = None
            person_mask_path: str | None = None
            if item["person_annotations"]:
                union_person = np.zeros((height, width), dtype=np.bool_)
                for pann in item["person_annotations"]:
                    union_person |= decode_coco_segmentation(pann["segmentation"], width, height)
                if union_person.any():
                    person_mask = union_person
                    p_file = masks_root / f"{iid}_person.png"
                    Image.fromarray(
                        np.where(union_person, 255, 0).astype(np.uint8), mode="L"
                    ).save(p_file)
                    person_mask_path = str(p_file.resolve())

            by_class: dict[str, np.ndarray] = {}
            spec_by_class: dict[str, dict[str, Any]] = {}
            for ann in item["target_annotations"]:
                if ann.get("segmentation") is None:
                    continue
                cat = ann["category"]
                seg_mask = decode_coco_segmentation(ann["segmentation"], width, height)
                if cat in by_class:
                    by_class[cat] |= seg_mask
                else:
                    by_class[cat] = seg_mask
                    spec_by_class[cat] = ann["spec"]

            region_records: list[dict[str, Any]] = []
            has_building_part = False
            for cat in sorted(by_class):
                raw_mask = by_class[cat]
                effective = raw_mask & ~person_mask if person_mask is not None else raw_mask
                eff_ratio = float(effective.mean())
                if eff_ratio < min_area_ratio:
                    exclusions["region_area_below_threshold_after_person"] += 1
                    continue
                if not _has_valid_color_pixels(image, effective):
                    exclusions["region_no_valid_color_pixels"] += 1
                    continue
                spec = spec_by_class[cat]
                label = spec.get("part") or spec.get("terrain")
                if spec.get("part") is not None:
                    has_building_part = True
                mask_file = masks_root / f"{iid}_{cat}.png"
                Image.fromarray(
                    np.where(raw_mask, 255, 0).astype(np.uint8), mode="L"
                ).save(mask_file)
                region_uuid = uuid.uuid5(DATASET_NAMESPACE, f"region:{dataset_name}:{iid}:{cat}")
                region_records.append(
                    {
                        "region_id": str(region_uuid),
                        "source_class": cat,
                        "label": label,
                        "role": spec.get("role"),
                        "terrain": spec.get("terrain"),
                        "material": spec.get("material"),
                        "mask_path": str(mask_file.resolve()),
                        "bbox": _mask_bbox(effective),
                        "area_ratio": eff_ratio,
                        "label_source": "human",
                    }
                )

            if not region_records:
                exclusions["no_valid_regions_after_person_and_color"] += 1
                continue
            whole_mask = ~person_mask if person_mask is not None else np.ones(
                (height, width), dtype=np.bool_
            )
            if not _has_valid_color_pixels(image, whole_mask):
                exclusions["image_no_valid_color_pixels"] += 1
                continue

        domain = "real_building" if has_building_part else "real_terrain"
        cluster_id = subject_map[iid]
        asset_uuid = uuid.uuid5(DATASET_NAMESPACE, f"asset:{dataset_name}:{iid}")
        subject_uuid = uuid.uuid5(
            DATASET_NAMESPACE, f"subject:{dataset_name}:{domain}:{cluster_id}"
        )
        color_output_path = str((colors_root / f"{iid}_color.json").resolve())
        prepared_records.append(
            {
                "image_id": iid,
                "asset_id": str(asset_uuid),
                "subject_id": str(subject_uuid),
                "subject_cluster_id": cluster_id,
                "domain": domain,
                "storage_path": item["storage_path"],
                "sha256": item["sha256"],
                "phash": item["phash"],
                "width": width,
                "height": height,
                "url": item["url"],
                "coco_url": item.get("coco_url") or "",
                "flickr_url": item.get("flickr_url") or "",
                "author": item.get("author"),
                "license": item["license"],
                "license_url": item.get("license_url") or "",
                "date_captured": item.get("date_captured"),
                "attribution_source": item.get("attribution_source") or "coco_native",
                "flickr_photo_id": item.get("flickr_photo_id")
                or extract_flickr_photo_id(item.get("url")),
                "person_mask_path": person_mask_path,
                "color_output_path": color_output_path,
                "regions": region_records,
            }
        )

    return {
        "records": prepared_records,
        "exclusions": dict(sorted(exclusions.items())),
    }


def _attribution_text(dataset_name: str, record: dict[str, Any]) -> str:
    author = record.get("author")
    lic = record["license"]
    url = record["url"]
    if author:
        return f"{dataset_name}:{author}:{lic}:{url}"
    return f"{dataset_name}:{lic}:{url}"


def register_dataset_records_in_db(
    session: Session,
    records: list[dict[str, Any]],
    *,
    dataset_name: str = "coco_stuff_164k",
    taxonomy_version: str = "0.1.0",
    retrieved_at: datetime | None = None,
) -> dict[str, Any]:
    """準備済みデータセットレコードを既存DBスキーマへ登録し、selection JSONを返す。"""
    now = retrieved_at or datetime.now(UTC)
    selection_assets: list[dict[str, Any]] = []

    for rec in records:
        source_url = rec["url"]
        source = session.scalar(select(Source).where(Source.url == source_url))
        if source is None:
            source = Source(
                id=uuid.uuid5(DATASET_NAMESPACE, f"source:{dataset_name}:{source_url}"),
                url=source_url,
                site=dataset_name,
                author=rec.get("author"),
                license=rec["license"],
                license_class="open",
                attribution=_attribution_text(dataset_name, rec),
                retrieved_at=now,
                policy={
                    "dataset": dataset_name,
                    "annotation_license": "cc-by-4.0",
                    "attribution_source": rec["attribution_source"],
                },
            )
            session.add(source)
            session.flush()

        subject_uuid = uuid.UUID(rec["subject_id"])
        subject = session.get(Subject, subject_uuid)
        if subject is None:
            subject = Subject(
                id=subject_uuid,
                name=f"{dataset_name}:{rec['subject_cluster_id']}",
                domain=rec["domain"],
                location=None,
                era=None,
                taxonomy_version=taxonomy_version,
                scene_attributes={},
            )
            session.add(subject)
            session.flush()

        asset_uuid = uuid.UUID(rec["asset_id"])
        asset = session.get(Asset, asset_uuid)
        if asset is None:
            asset = Asset(
                id=asset_uuid,
                source_id=source.id,
                subject_id=subject.id,
                collected_title=None,
                collected_location=None,
                url=rec["coco_url"] or rec["flickr_url"] or source_url,
                sha256=rec["sha256"],
                phash=rec["phash"],
                width=rec["width"],
                height=rec["height"],
                storage_path=rec["storage_path"],
                domain=rec["domain"],
                license_class="open",
                search_provider=None,
                search_query=None,
                search_parameters=None,
                result_rank=None,
                result_page=None,
                retrieved_at=now,
                taxonomy_version=taxonomy_version,
                scene_attributes={},
                quality={
                    "license": rec["license"],
                    "license_url": rec["license_url"],
                    "author": rec.get("author"),
                    "dataset": dataset_name,
                    "dataset_image_id": rec["image_id"],
                    "flickr_photo_id": rec.get("flickr_photo_id"),
                    "rights": {},
                },
            )
            session.add(asset)
            session.flush()

        # 1. prep run + job
        prep_payload = {"input_path": rec["storage_path"], "dataset": dataset_name}
        prep_hash = hashlib.sha256(
            json.dumps(prep_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        prep_run = ProcessingRun(
            id=uuid.uuid5(DATASET_NAMESPACE, f"prep:{dataset_name}:{rec['image_id']}"),
            stage="prep",
            model_name=PREP_MODEL_NAME,
            weights_hash=None,
            license_class="open",
            config_hash=prep_hash,
            parameters={"payload": prep_payload},
            output_paths={"image": rec["storage_path"]},
            code_version=CODE_VERSION,
            taxonomy_version=taxonomy_version,
            node="dataset-ingest",
            started_at=now,
            finished_at=now,
            failure_reason=None,
        )
        session.add(prep_run)
        session.flush()
        session.add(
            Job(
                id=uuid.uuid5(DATASET_NAMESPACE, f"job:prep:{dataset_name}:{rec['image_id']}"),
                stage="prep",
                asset_id=asset.id,
                stage_config_hash=prep_hash,
                payload=prep_payload,
                status="succeeded",
                attempts=1,
                run_id=prep_run.id,
            )
        )

        # 2. segment run + job + regions (label_source="human", model_name="dataset-mask-v1")
        seg_payload = {
            "method": MODEL_NAME,
            "dataset": dataset_name,
            "input_path": rec["storage_path"],
            "input_run_id": str(prep_run.id),
        }
        seg_outputs = {
            f"region:{r['region_id']}": r["mask_path"] for r in rec["regions"]
        }
        seg_hash = hashlib.sha256(
            json.dumps(
                {"payload": seg_payload, "outputs": seg_outputs},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        seg_run = ProcessingRun(
            id=uuid.uuid5(DATASET_NAMESPACE, f"segment:{dataset_name}:{rec['image_id']}"),
            stage="segment",
            model_name=MODEL_NAME,
            weights_hash=None,
            license_class="open",
            config_hash=seg_hash,
            parameters={
                "payload": seg_payload,
                "metrics": {"width": rec["width"], "height": rec["height"]},
                "input_sha256": rec["sha256"],
            },
            output_paths=seg_outputs,
            code_version=CODE_VERSION,
            taxonomy_version=taxonomy_version,
            node="dataset-ingest",
            started_at=now,
            finished_at=now,
            failure_reason=None,
        )
        session.add(seg_run)
        session.flush()
        session.add(ProcessingRunInput(run_id=seg_run.id, input_run_id=prep_run.id))
        session.add(
            Job(
                id=uuid.uuid5(DATASET_NAMESPACE, f"job:segment:{dataset_name}:{rec['image_id']}"),
                stage="segment",
                asset_id=asset.id,
                stage_config_hash=seg_hash,
                payload=seg_payload,
                status="succeeded",
                attempts=1,
                run_id=seg_run.id,
            )
        )

        for r in rec["regions"]:
            session.add(
                Region(
                    id=uuid.UUID(r["region_id"]),
                    asset_id=asset.id,
                    processing_run_id=seg_run.id,
                    taxonomy_version=taxonomy_version,
                    label=r["label"],
                    instance_id=r["source_class"],
                    mask_path=r["mask_path"],
                    bbox=r["bbox"],
                    normalized_height=None,
                    orientation=None,
                    terrain_attributes={
                        "dataset_class": r["source_class"],
                        "role": r["role"],
                        "terrain": r["terrain"],
                        "material": r["material"],
                    },
                    label_source="human",
                    confidence=1.0,
                    area_ratio=r["area_ratio"],
                )
            )
        session.flush()

        # 3. color run + job via existing color_stage.prepare & register
        region_refs = color_stage.region_inputs(session, asset.id, seg_run.id)
        color_payload: dict[str, Any] = {
            "input_path": rec["storage_path"],
            "input_sha256": rec["sha256"],
            "input_run_id": str(prep_run.id),
            "region_run_id": str(seg_run.id),
            "regions": region_refs,
            "output_path": rec["color_output_path"],
            "license_class": "open",
            "taxonomy_version": taxonomy_version,
        }
        if rec["person_mask_path"]:
            color_payload["person_mask"] = rec["person_mask_path"]
        c_hash = color_stage.config_hash(color_payload)
        claim = Claim(
            id=uuid.uuid5(DATASET_NAMESPACE, f"job:color:{dataset_name}:{rec['image_id']}"),
            token=uuid.uuid5(DATASET_NAMESPACE, f"token:color:{dataset_name}:{rec['image_id']}"),
            stage="color",
            asset_id=asset.id,
            config_hash=c_hash,
            payload=color_payload,
            attempt=1,
            started_at=now,
        )
        prepared = color_stage.prepare(claim)
        for temp_path, target_path in prepared.files:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.replace(target_path)

        color_run = ProcessingRun(
            id=uuid.uuid5(DATASET_NAMESPACE, f"color:{dataset_name}:{rec['image_id']}"),
            stage="color",
            model_name=None,
            weights_hash=None,
            license_class=prepared.info.license_class,
            config_hash=c_hash,
            parameters=prepared.info.parameters,
            output_paths={"color": rec["color_output_path"]},
            code_version=prepared.info.code_version,
            taxonomy_version=taxonomy_version,
            node="dataset-ingest",
            started_at=now,
            finished_at=now,
            failure_reason=None,
        )
        session.add(color_run)
        session.flush()
        color_stage.register(session, color_run, prepared.data)
        session.add(
            Job(
                id=claim.id,
                stage="color",
                asset_id=asset.id,
                stage_config_hash=c_hash,
                payload=color_payload,
                status="succeeded",
                attempts=1,
                run_id=color_run.id,
            )
        )
        session.flush()

        selection_assets.append(
            {
                "asset_id": str(asset.id),
                "prep_run_id": str(prep_run.id),
                "segment_run_id": str(seg_run.id),
                "color_run_id": str(color_run.id),
            }
        )

    selection_assets.sort(key=lambda item: item["asset_id"])
    return {
        "taxonomy_version": taxonomy_version,
        "dataset": dataset_name,
        "assets": selection_assets,
    }


def _process_single_offline_record(
    rec: dict[str, Any],
    *,
    dataset_name: str,
    taxonomy_version: str,
    group_members: dict[str, list[str]],
    supported_by_domain: dict[str, list[str]],
) -> dict[str, Any]:
    """1画像分の色抽出・和集合グループ・ポータブル設定ハッシュを決定的に計算する。"""
    aid = rec["asset_id"]
    sid = rec["subject_id"]
    source_id = str(uuid.uuid5(DATASET_NAMESPACE, f"source:{dataset_name}:{rec['url']}"))
    prep_id = str(uuid.uuid5(DATASET_NAMESPACE, f"prep:{dataset_name}:{rec['image_id']}"))
    seg_id = str(uuid.uuid5(DATASET_NAMESPACE, f"segment:{dataset_name}:{rec['image_id']}"))
    color_id = str(uuid.uuid5(DATASET_NAMESPACE, f"color:{dataset_name}:{rec['image_id']}"))

    selection_item = {
        "asset_id": aid,
        "prep_run_id": prep_id,
        "segment_run_id": seg_id,
        "color_run_id": color_id,
    }
    source_data = {
        "id": source_id,
        "url": rec["url"],
        "site": dataset_name,
        "author": rec.get("author"),
        "license": rec["license"],
        "license_class": "open",
        "attribution": _attribution_text(dataset_name, rec),
        "policy": {
            "dataset": dataset_name,
            "annotation_license": "cc-by-4.0",
            "attribution_source": rec["attribution_source"],
        },
    }
    subject_data = {
        "id": sid,
        "name": f"{dataset_name}:{rec['subject_cluster_id']}",
        "domain": rec["domain"],
        "location": None,
        "era": None,
        "taxonomy_version": taxonomy_version,
        "scene_attributes": {},
    }
    asset_data = {
        "id": aid,
        "source_id": source_id,
        "subject_id": sid,
        "sha256": rec["sha256"],
        "domain": rec["domain"],
        "license_class": "open",
        "taxonomy_version": taxonomy_version,
        "scene_attributes": {},
        "quality": {
            "license": rec["license"],
            "license_url": rec["license_url"],
            "author": rec.get("author"),
            "dataset": dataset_name,
            "dataset_image_id": rec["image_id"],
            "flickr_photo_id": rec.get("flickr_photo_id"),
            "rights": {},
        },
        "selection": selection_item,
        "subject": subject_data,
        "candidates": [],
        "d15_license": {"asset": rec["license"], "source": rec["license"]},
    }
    asset_row = {
        "id": aid,
        "sha256": rec["sha256"],
        "domain": rec["domain"],
        "subject_id": sid,
        "representative_id": aid,
        "eligible": True,
        "reasons": [],
        "data": asset_data,
        "rights_eligible": True,
        "analysis_available": True,
    }
    provenance_row = {"asset_id": aid, "source_id": source_id, "data": source_data}

    region_refs = sorted(
        [
            {
                "region_id": r["region_id"],
                "mask_path": r["mask_path"],
                "label_source": "human",
                "size": [rec["width"], rec["height"]],
            }
            for r in rec["regions"]
        ],
        key=lambda x: x["region_id"],
    )
    color_payload: dict[str, Any] = {
        "input_path": rec["storage_path"],
        "input_sha256": rec["sha256"],
        "input_run_id": prep_id,
        "region_run_id": seg_id,
        "regions": region_refs,
        "output_path": rec["color_output_path"],
        "license_class": "open",
        "taxonomy_version": taxonomy_version,
    }
    if rec["person_mask_path"]:
        color_payload["person_mask"] = rec["person_mask_path"]
    claim_hash = color_stage.config_hash(color_payload)

    # snapshot に保存する config_hash は配置先ディレクトリ非依存の決定的識別子から算出する
    region_digests = []
    for ref in region_refs:
        with Path(ref["mask_path"]).open("rb") as stream:
            mask_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        region_digests.append(
            {
                "region_id": ref["region_id"],
                "label_source": ref["label_source"],
                "size": ref["size"],
                "mask_sha256": mask_sha,
            }
        )
    person_mask_sha = None
    if rec["person_mask_path"]:
        with Path(rec["person_mask_path"]).open("rb") as stream:
            person_mask_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    portable_payload = {
        "code_version": color_stage.CODE_VERSION,
        "dataset": dataset_name,
        "image_id": rec["image_id"],
        "input_sha256": rec["sha256"],
        "taxonomy_version": taxonomy_version,
        "license_class": "open",
        "regions": region_digests,
        "person_mask_sha256": person_mask_sha,
    }
    portable_hash = hashlib.sha256(
        json.dumps(
            portable_payload, sort_keys=True, ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()

    claim = Claim(
        id=uuid.uuid5(DATASET_NAMESPACE, f"job:color:{dataset_name}:{rec['image_id']}"),
        token=uuid.uuid5(DATASET_NAMESPACE, f"token:color:{dataset_name}:{rec['image_id']}"),
        stage="color",
        asset_id=uuid.UUID(aid),
        config_hash=claim_hash,
        payload=color_payload,
        attempt=1,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    prepared = color_stage.prepare(claim)
    for temp_path, _ in prepared.files:
        temp_path.unlink(missing_ok=True)

    run_rows = [
        {
            "id": prep_id,
            "stage": "prep",
            "data": {
                "id": prep_id,
                "stage": "prep",
                "model_name": PREP_MODEL_NAME,
                "weights_hash": None,
                "license_class": "open",
                "taxonomy_version": taxonomy_version,
                "input_run_ids": [],
            },
        },
        {
            "id": seg_id,
            "stage": "segment",
            "data": {
                "id": seg_id,
                "stage": "segment",
                "model_name": MODEL_NAME,
                "weights_hash": None,
                "license_class": "open",
                "taxonomy_version": taxonomy_version,
                "parameters": {
                    "payload": {"method": MODEL_NAME, "dataset": dataset_name},
                    "metrics": {"width": rec["width"], "height": rec["height"]},
                },
                "input_run_ids": [prep_id],
            },
        },
        {
            "id": color_id,
            "stage": "color",
            "data": {
                "id": color_id,
                "stage": "color",
                "model_name": None,
                "weights_hash": None,
                "license_class": "open",
                "config_hash": portable_hash,
                "taxonomy_version": taxonomy_version,
                "input_run_ids": [prep_id, seg_id],
            },
        },
    ]

    supported_labels = set(supported_by_domain.get(rec["domain"], []))
    region_rows = [
        {
            "id": r["region_id"],
            "asset_id": aid,
            "run_id": seg_id,
            "label": r["label"],
            "data": {
                "id": r["region_id"],
                "asset_id": aid,
                "processing_run_id": seg_id,
                "taxonomy_version": taxonomy_version,
                "label": r["label"],
                "instance_id": r["source_class"],
                "bbox": r["bbox"],
                "normalized_height": None,
                "orientation": None,
                "terrain_attributes": {
                    "dataset_class": r["source_class"],
                    "role": r["role"],
                    "terrain": r["terrain"],
                    "material": r["material"],
                },
                "label_source": "human",
                "confidence": 1.0,
                "area_ratio": r["area_ratio"],
            },
        }
        for r in rec["regions"]
    ]

    observation_rows: list[dict[str, Any]] = []
    for idx, obs in enumerate(prepared.data["observations"]):
        oid = str(uuid.uuid5(uuid.UUID(color_id), f"whole:{idx}"))
        observation_rows.append(
            {
                "id": oid,
                "asset_id": aid,
                "region_id": None,
                "run_id": color_id,
                "eligible": False,
                "reasons": ["whole_image"],
                "data": obs,
                "quality_eligible": False,
            }
        )
    label_by_rid = {r["region_id"]: r["label"] for r in rec["regions"]}
    for reg_entry in prepared.data["regions"]:
        rid = reg_entry["region_id"]
        is_supported = label_by_rid[rid] in supported_labels
        for idx, obs in enumerate(reg_entry["observations"]):
            oid = str(uuid.uuid5(uuid.UUID(color_id), f"region:{rid}:{idx}"))
            observation_rows.append(
                {
                    "id": oid,
                    "asset_id": aid,
                    "region_id": rid,
                    "run_id": color_id,
                    "eligible": is_supported,
                    "reasons": [] if is_supported else ["unvalidated_label"],
                    "data": obs,
                    "quality_eligible": is_supported,
                }
            )

    relation_rows: list[dict[str, Any]] = []
    for idx, rel in enumerate(prepared.data["relations"]):
        is_supported = (
            label_by_rid[rel["region_a"]] in supported_labels
            and label_by_rid[rel["region_b"]] in supported_labels
        )
        rel_id = str(uuid.uuid5(uuid.UUID(color_id), f"relation:{idx}"))
        relation_rows.append(
            {
                "id": rel_id,
                "asset_id": aid,
                "run_id": color_id,
                "eligible": is_supported,
                "reasons": [] if is_supported else ["unvalidated_label"],
                "data": rel,
                "quality_eligible": is_supported,
            }
        )

    # C3: 同一画像・同一公開roleの複数マスクは和集合から1回だけ色・面積抽出
    group_rows: list[dict[str, Any]] = []
    with Image.open(rec["storage_path"]) as image:
        people = None
        if rec["person_mask_path"]:
            with Image.open(rec["person_mask_path"]) as pm:
                people = np.asarray(pm.convert("L")) != 0
        masks_by_rid = {
            ref["region_id"]: color_stage._region_mask(ref, image.size)
            for ref in region_refs
        }
        for role_key, members in sorted(group_members.items()):
            if not role_key.startswith(rec["domain"] + "/"):
                continue
            member_ids = [
                ref["region_id"]
                for ref in region_refs
                if label_by_rid[ref["region_id"]] in members
            ]
            if not member_ids:
                continue
            union_mask = np.logical_or.reduce([masks_by_rid[rid] for rid in member_ids])
            if people is not None:
                union_mask &= ~people
            if not union_mask.any():
                continue
            group_rows.append(
                {
                    "id": str(uuid.uuid5(uuid.UUID(color_id), role_key)),
                    "asset_id": aid,
                    "run_id": color_id,
                    "role": role_key,
                    "eligible": True,
                    "data": {
                        "members": members,
                        "region_ids": member_ids,
                        "area_ratio": float(union_mask.mean()),
                        "observations": color_stage.extract_colors(image, union_mask),
                        "input_config_hash": portable_hash,
                        "color_code_version": color_stage.CODE_VERSION,
                    },
                    "quality_eligible": True,
                    "reasons": [],
                }
            )

    return {
        "asset_id": aid,
        "selection_item": selection_item,
        "asset": asset_row,
        "provenance": provenance_row,
        "runs": run_rows,
        "regions": region_rows,
        "observations": observation_rows,
        "relations": relation_rows,
        "groups": group_rows,
    }


def build_offline_snapshot(
    records: list[dict[str, Any]],
    output: Path,
    *,
    quality: dict[str, Any],
    code_version: str = CODE_VERSION,
    dataset_name: str = "coco_stuff_164k",
    taxonomy_version: str = "0.1.0",
    max_workers: int = 1,
) -> dict[str, Any]:
    """DB接続なしで固定Parquet snapshot（snapshot.verify通過・64桁SHA-256）を決定的に生成する。"""
    import tempfile
    from concurrent.futures import ProcessPoolExecutor
    from functools import partial

    import duckdb

    from colorstats.stats.snapshot import TABLES, _verify_files, canonical, digest

    root = Path(output)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)

    sorted_records = sorted(records, key=lambda r: r["asset_id"])
    group_members = quality.get("group_members") or {}
    supported_by_domain = quality.get("supported_by_domain") or {}
    worker_fn = partial(
        _process_single_offline_record,
        dataset_name=dataset_name,
        taxonomy_version=taxonomy_version,
        group_members=group_members,
        supported_by_domain=supported_by_domain,
    )

    if max_workers > 1 and len(sorted_records) > 1:
        with ProcessPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(worker_fn, sorted_records))
    else:
        results = [worker_fn(rec) for rec in sorted_records]

    results.sort(key=lambda item: item["asset_id"])
    selection_assets: list[dict[str, Any]] = []
    rows: dict[str, list[dict[str, Any]]] = {table: [] for table in TABLES}
    for item in results:
        selection_assets.append(item["selection_item"])
        rows["assets"].append(item["asset"])
        rows["provenance"].append(item["provenance"])
        rows["runs"].extend(item["runs"])
        rows["regions"].extend(item["regions"])
        rows["observations"].extend(item["observations"])
        rows["relations"].extend(item["relations"])
        rows["groups"].extend(item["groups"])

    selection = {
        "taxonomy_version": taxonomy_version,
        "dataset": dataset_name,
        "assets": sorted(selection_assets, key=lambda x: x["asset_id"]),
    }
    quality_norm = json.loads(canonical(quality))

    with tempfile.TemporaryDirectory(prefix="colorstats-190-") as temporary:
        temp_dir = Path(temporary)
        with duckdb.connect(str(temp_dir / "work.duckdb"), config={"threads": 1}) as db:
            for table, schema in TABLES.items():
                db.execute(f"CREATE TABLE {table} ({schema})")
                jsonl_path = temp_dir / f"{table}.jsonl"
                with jsonl_path.open("w", encoding="utf-8") as stream:
                    for row in rows[table]:
                        stream.write(canonical(row) + "\n")
                if rows[table]:
                    cols = {r[0]: r[1] for r in db.execute(f"DESCRIBE {table}").fetchall()}
                    db.read_json(
                        str(jsonl_path), columns=cols, format="newline_delimited"
                    ).insert_into(table)

            counts: dict[str, int] = {
                "assets": len(rows["assets"]),
                "rights_eligible": len(rows["assets"]),
                "analysis_eligible": len(rows["assets"]),
                "sha_distinct": len({r["sha256"] for r in rows["assets"]}),
                "representatives": len(rows["assets"]),
                "confirmed_subjects": len({r["subject_id"] for r in rows["assets"]}),
            }
            for table in TABLES:
                counts[f"{table}_rows"] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("observations", "relations", "groups"):
                counts[f"{table}_eligible"] = db.execute(
                    f"SELECT count(*) FROM {table} WHERE eligible"
                ).fetchone()[0]

            manifest: dict[str, Any] = {
                "format_version": 2,
                "gate_version": "D15-v2",
                "access_scope": "internal",
                "code_version": code_version,
                "taxonomy_version": taxonomy_version,
                "selection": selection,
                "selection_hash": digest(selection),
                "quality": quality_norm,
                "config_hash": digest(quality_norm),
                "transaction": {"isolation": "offline_deterministic", "read_only": "on"},
                "counts": counts,
                "exclusions": {},
                "files": {},
                "duckdb_version": duckdb.__version__,
                "input_run_ids": [
                    rid for (rid,) in db.execute("SELECT id FROM runs ORDER BY id").fetchall()
                ],
            }
            for table in TABLES:
                parquet_path = root / f"{table}.parquet"
                db.execute(
                    f"COPY (SELECT * FROM {table} ORDER BY ALL) TO ? (FORMAT PARQUET)",
                    [str(parquet_path)],
                )
                with parquet_path.open("rb") as stream:
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
                manifest["files"][parquet_path.name] = {
                    "sha256": sha,
                    "rows": counts[f"{table}_rows"],
                }
            manifest["snapshot_id"] = digest(manifest)
            _verify_files(root, manifest)
            (root / "manifest.json").write_text(canonical(manifest) + "\n", encoding="utf-8")
            return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="COCO-Stuff 164K 既存データセットの取込みと固定snapshot生成"
    )
    parser.add_argument("--config", type=Path, default=Path("configs/dataset_sources.yaml"))
    parser.add_argument("--quality", type=Path, default=Path("configs/dataset_stats.yaml"))
    parser.add_argument("--coco-json", type=Path, nargs="+", required=True)
    parser.add_argument("--openimages-csv", type=Path, nargs="*", default=[])
    parser.add_argument("--image-dir", type=Path, nargs="+", required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--snapshot-dir", type=Path)
    parser.add_argument("--selection-out", type=Path)
    parser.add_argument("--mode", choices=("db", "offline-snapshot"), default="offline-snapshot")
    parser.add_argument("--code-version", default=CODE_VERSION)
    args = parser.parse_args(argv)

    cfg = load_dataset_sources_config(args.config)
    ds_cfg = cfg["datasets"]["coco_stuff_164k"]
    selected = select_coco_candidates(
        args.coco_json,
        ds_cfg,
        openimages_attribution_csvs=args.openimages_csv or None,
    )

    if args.mode == "db":
        engine = create_engine(os.environ["DATABASE_URL"])
        try:
            with Session(engine) as session:
                prepared = prepare_dataset_records(
                    selected["selected_candidates"],
                    image_dirs=args.image_dir,
                    output_dir=args.work_dir,
                    dataset_config=ds_cfg,
                    session=session,
                )
                selection = register_dataset_records_in_db(
                    session,
                    prepared["records"],
                    taxonomy_version=cfg["taxonomy_version"],
                )
                session.commit()
            if args.selection_out:
                args.selection_out.parent.mkdir(parents=True, exist_ok=True)
                args.selection_out.write_text(
                    json.dumps(selection, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            summary: dict[str, Any] = {
                "mode": "db",
                "d15_eligible_images": selected["d15_eligible_images"],
                "registered_assets": len(selection["assets"]),
                "selection_exclusions": selected["exclusions"],
                "ingest_exclusions": prepared["exclusions"],
            }
            if args.snapshot_dir:
                from colorstats.stats.snapshot import execute
                from colorstats.stats.snapshot_cli import load_quality

                quality = load_quality(args.quality)
                manifest = execute(
                    engine,
                    selection,
                    args.snapshot_dir,
                    quality=quality,
                    code_version=args.code_version,
                )
                summary["snapshot_id"] = manifest["snapshot_id"]
                summary["snapshot_counts"] = manifest["counts"]
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        finally:
            engine.dispose()
        return 0

    prepared = prepare_dataset_records(
        selected["selected_candidates"],
        image_dirs=args.image_dir,
        output_dir=args.work_dir,
        dataset_config=ds_cfg,
    )
    if args.snapshot_dir is None:
        parser.error("--mode offline-snapshot では --snapshot-dir が必要です")
    from colorstats.stats.snapshot_cli import load_quality

    quality = load_quality(args.quality)
    manifest = build_offline_snapshot(
        prepared["records"],
        args.snapshot_dir,
        quality=quality,
        code_version=args.code_version,
        taxonomy_version=cfg["taxonomy_version"],
    )
    summary = {
        "mode": "offline-snapshot",
        "d15_eligible_images": selected["d15_eligible_images"],
        "ingested_assets": len(prepared["records"]),
        "selection_exclusions": selected["exclusions"],
        "ingest_exclusions": prepared["exclusions"],
        "snapshot_id": manifest["snapshot_id"],
        "snapshot_counts": manifest["counts"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
