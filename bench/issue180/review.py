"""固定した旧新runから領域を提示し、三値回答を採否と分けて追記する。"""

import base64
import hashlib
import html
import io
import json
import re
import socket
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np
from bench.issue114 import mobile
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from colorstats import retention
from colorstats.analyze import region_policy, segment
from colorstats.review_html import _check_image, _image_media, image_tag, validate_html
from colorstats.rights import combine_license
from colorstats.schema.models import (
    Asset,
    Job,
    ProcessingRun,
    ProcessingRunInput,
    Region,
    RetentionFile,
)

TEMPLATE = "issue180-regions-v1"
LABELS = {"ground_soil", "ground_grass", "rock_face", "rock_scree", "sand", "snow_ice",
          "path_natural", "vegetation_low", "vegetation_tree_canopy", "tree_trunk"}
STRATA = {"soil_grass", "rock_scree", "soil_path_sand", "wooded_mountain", "snow"}
SEMANTIC_NAMES = {4: "木", 9: "草", 13: "地面", 16: "山", 17: "植物", 29: "田畑",
                  34: "岩・石", 46: "砂", 52: "道", 66: "花", 68: "丘", 72: "ヤシ",
                  91: "未舗装の道", 94: "地面・土"}
INSTRUCTIONS = ("<p>各領域のキーごとに「正しい／誤り／曖昧」を明記してください。省略を正しいとは"
                "扱いません。全画像・全領域の確認後、最初に「全画像・全提示領域確認済み」、次に"
                "「1/raw/ground_grass/0: 正しい」の形式で返信してください。"
                "理由は「；」で続けられます。"
                "欠測と除外理由は参考表示です。画像の採否や統計承認には反映しません。</p>")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def _read(session, asset, path, kind, host, sources, expected=None):
    retention.assert_usable(session, asset.id, images=True)
    path = str(Path(path).resolve())
    record = session.scalar(select(RetentionFile).where(
        RetentionFile.asset_id == asset.id, RetentionFile.host == host,
        RetentionFile.path == path, RetentionFile.kind == kind,
        RetentionFile.released_at.is_(None), RetentionFile.deleted_at.is_(None),
    ))
    if record is None:
        raise ValueError("評価入力の有効な保持参照がありません")
    raw = Path(path).read_bytes()
    digest = _sha(raw)
    if expected is not None and digest != expected:
        raise ValueError("評価入力の固定SHAが一致しません")
    if path in sources and sources[path] != digest:
        raise ValueError("同じ入力が読み取り中に変わりました")
    sources[path] = digest
    return raw


def _uri(raw):
    with Image.open(io.BytesIO(raw)) as image:
        media = _image_media(image)
    uri = f"data:image/{media};base64," + base64.b64encode(raw).decode()
    _check_image(uri, _sha(raw))
    return uri


def _png(raw, size, *, semantic=False):
    with Image.open(io.BytesIO(raw)) as image:
        array = np.array(image)
        if image.format != "PNG" or image.size != size or array.ndim != 2:
            raise ValueError("評価maskの形式・寸法が一致しません")
    if semantic:
        if not np.issubdtype(array.dtype, np.integer) or not np.isin(array, range(150)).all():
            raise ValueError("semanticのモデルIDが不正です")
        return array
    if not np.isin(array, [0, 255]).all():
        raise ValueError("評価maskは二値PNGが必要です")
    return array != 0


def _run(session, asset, rid, stage):
    run = session.get(ProcessingRun, UUID(rid))
    job = session.scalar(select(Job).where(Job.run_id == UUID(rid), Job.asset_id == asset.id,
                                         Job.stage == stage, Job.status == "succeeded"))
    if run is None or job is None or not run.finished_at or run.failure_reason:
        raise ValueError("評価には同じassetの成功runが必要です")
    return run


def _prediction(session, asset, run, prep, version, host, sources):
    expected_method = {v: k for k, v in region_policy.METHOD_VERSIONS.items()}.get(version)
    if expected_method is None:
        raise ValueError("未対応のregion-policy版です")
    payload = run.parameters["payload"]
    parameters = {k: v for k, v in run.parameters.items() if k not in {"metrics", "region_policy"}}
    if (payload["method"] != expected_method or segment._digest(parameters) != run.config_hash
            or payload["input_run_id"] != str(prep.id)
            or session.get(ProcessingRunInput, (run.id, prep.id)) is None):
        raise ValueError("旧新版のmethod・設定・prep依存が一致しません")
    policy = region_policy.reference(run)
    if (policy["version"] != version or policy["policy_hash"] != region_policy.policy_hash(version)
            or policy["parent_table"] != region_policy.parent_table_reference(version)):
        raise ValueError("評価policyの版・SHAが一致しません")
    path = payload["input_path"]
    if path not in prep.output_paths.values() or policy["input_sha256"] != payload["input_sha256"]:
        raise ValueError("prepの入力参照が一致しません")
    raw = _read(session, asset, path, "derived", host, sources, payload["input_sha256"])
    with Image.open(io.BytesIO(raw)) as image:
        size = image.size
        if list(size) != policy["size"] or image.getexif().get(274, 1) != 1:
            raise ValueError("prepの座標・向きが一致しません")
    semantic_raw = _read(session, asset, policy["semantic"]["path"], "mask", host, sources,
                         policy["semantic"]["sha256"])
    semantic = _png(semantic_raw, size, semantic=True)
    regions = list(session.scalars(select(Region).where(
        Region.processing_run_id == run.id, Region.asset_id == asset.id)))
    regions.sort(key=lambda r: int(r.instance_id))
    rows, signatures = [], []
    for region in regions:
        raw = _read(session, asset, region.mask_path, "mask", host, sources)
        mask = _png(raw, size)
        y, x = np.nonzero(mask)
        bbox = [int(x.min()), int(y.min()), int(x.max()) + 1, int(y.max()) + 1] if len(x) else []
        if (bbox != region.bbox
                or not np.isclose(mask.mean(), region.area_ratio, rtol=0, atol=1e-12)):
            raise ValueError("raw候補がDBのbbox・area_ratioと一致しません")
        rows.append((region.label, mask, region.confidence))
        signatures.append((region.label, region.instance_id, region.confidence, _sha(raw)))
    masks, reasons, metrics = region_policy.constrain(
        semantic, rows, payload["prompts"], version=version)
    if metrics != policy["metrics"] or set(masks) != set(policy["roles"]):
        raise ValueError("保存したpolicy診断を再現できません")
    for group, arrays in (("roles", masks), ("exclusions", reasons)):
        if set(arrays) != set(policy[group]):
            raise ValueError("保存したmask集合が一致しません")
        for key, array in arrays.items():
            record = policy[group][key]
            saved = _png(_read(session, asset, record["path"], "mask", host, sources,
                               record["sha256"]), size)
            if not np.array_equal(saved, array):
                raise ValueError("保存した有効mask・除外理由を再現できません")
    return semantic, rows, masks, reasons, signatures, _sha(semantic_raw), size


def _page(content):
    start = content.index("<p>すべてのファイルの、すべての番号を確認してください。")
    end = content.index("</p>", start) + 4
    return (content[:start] + INSTRUCTIONS + content[end:]).replace(
        "#114 写真の確認", "#180 領域の確認")


def _render(session, manifest, host):
    samples = manifest["samples"]
    if (manifest["format"] != TEMPLATE or not 1 <= len(samples) <= 60
            or len(samples) != manifest["sample_count"]
            or len({r["asset_id"] for r in samples}) != len(samples)
            or [r["number"] for r in samples] != list(range(1, len(samples) + 1))
            or any(r["stratum"] not in STRATA for r in samples)):
        raise ValueError("評価標本の件数・番号・層が不正です")
    cards, keys, sources, parents = [], [], {}, set()
    raw_shas = set()
    new_version = None
    names = json.loads(Path(region_policy.__file__).with_name(
        "oneformer-labels.json").read_text("utf-8"))
    for sample in samples:
        asset = session.get(Asset, UUID(sample["asset_id"]))
        if asset is None or asset.sha256 in raw_shas or asset.sha256 != sample["raw_sha256"]:
            raise ValueError("原画像の重複または標本SHAの不一致です")
        frozen = {k: manifest[k] for k in ("seed", "sample_count", "candidate_count",
                                          "selection_sha256", "plan_sha256", "code_commit")}
        frozen.update(number=sample["number"], stratum=sample["stratum"])
        if asset.quality.get("metadata", {}).get("issue180_evaluation") != frozen:
            raise ValueError("標本・計画が取得時のDB固定値と一致しません")
        raw_shas.add(asset.sha256)
        source = _uri(_read(session, asset, asset.storage_path, "raw", host, sources, asset.sha256))
        prep = _run(session, asset, sample["prep_run_id"], "prep")
        old = _run(session, asset, sample["old_run_id"], "segment")
        new = _run(session, asset, sample["new_run_id"], "segment")
        sample_new_version = region_policy.METHOD_VERSIONS.get(
            new.parameters.get("payload", {}).get("method"))
        if sample_new_version not in (
            region_policy.GROUND_VERSION,
            region_policy.GROUND_V3_VERSION,
        ):
            raise ValueError("新側runはground-evidence v2またはv3である必要があります")
        if new_version is None:
            new_version = sample_new_version
        elif sample_new_version != new_version:
            raise ValueError("同一manifest内にv2とv3のnew runが混在しています")
        old_data = _prediction(session, asset, old, prep, region_policy.VERSION, host, sources)
        new_data = _prediction(session, asset, new, prep, new_version, host, sources)
        if old_data[4:6] != new_data[4:6]:
            raise ValueError("旧新のraw候補・semanticが一致しません")
        fixed = ("models", "threshold", "text_threshold", "seed", "precision", "batch_size",
                 "box_batch_size", "input_sha256", "taxonomy_hash", "transform")
        if (any(old.parameters[k] != new.parameters[k] for k in fixed)
                or old.parameters["payload"]["prompts"] != new.parameters["payload"]["prompts"]):
            raise ValueError("旧新の推論設定が一致しません")
        parents.update((prep.id, old.id, new.id))
        semantic, rows, _, _, _, _, size = old_data
        prep_path = old.parameters["payload"]["input_path"]
        photo = _uri(_read(session, asset, prep_path, "derived", host, sources,
                           old.parameters["input_sha256"]))
        number = sample["number"]
        sections, regions = [], []
        for index, (label, mask, _) in enumerate(rows):
            if label in LABELS:
                regions.append((f"{number}/raw/{label}/{index}", label, mask, "raw"))
        allowed = {i for label in LABELS for i in region_policy.ALLOW.get(label, [])}
        for value in sorted(allowed):
            if (semantic == value).any():
                regions.append((f"{number}/semantic/{value}/0",
                                f"{SEMANTIC_NAMES[value]}（{names[str(value)]}）",
                                semantic == value, "raw"))
        for stage, data in (("old", old_data), ("new", new_data)):
            for role, mask in sorted(data[2].items()):
                if role.split("/")[-1] in LABELS | {"tree"}:
                    regions.append((f"{number}/{stage}/{role.split('/')[-1]}/0",
                                    role, mask, "effective"))
        for key, label, mask, kind in regions:
            if mask.any():
                keys.append(key)
                sections.append(f"<h3>領域キー：{html.escape(key)}</h3>"
                                + mobile.mask_section(label, mask, size, number=number, kind=kind))
            else:
                sections.append(f"<p>{html.escape(key)}：欠測</p>")
        for stage, data in (("old", old_data), ("new", new_data)):
            for reason in ("conflict", "coarse_support", "semantic_mismatch"):
                mask = data[3].get(reason)
                if mask is not None and mask.any():
                    sections.append(f"<h3>{stage}の参考：{reason}（回答対象外）</h3>"
                                    + mobile.mask_section(reason, mask, size, number=number,
                                                          kind="exclusion"))
        cards.append(f'<article id="n{number}" style="--photo:url(\'{photo}\')" '
                     f'data-photo-sha256="{sources[str(Path(prep_path).resolve())]}">'
                     f'<h2>番号 {number}</h2><p>原画像（元byte・全体確認用）</p>'
                     + image_tag(source, "原画像", "raw")
                     + f'<p>出典・帰属：{html.escape(asset.quality.get("attribution") or "")}</p>'
                     + "".join(sections) + "</article>")
    return cards, keys, sources, parents


def build(db, manifest_path, expected_sha, output, *, host=None):
    """固定manifestと成功runから提示物を作りSHAをDBへ追記する。既存出力は拒否する。"""
    host = host or socket.gethostname()
    output = Path(output)
    mobile._private_output(output)
    raw = Path(manifest_path).read_bytes()
    if _sha(raw) != expected_sha:
        raise ValueError("評価manifestの固定SHAが一致しません")
    manifest = json.loads(raw)
    with Session(db) as session, session.begin():
        retention.lock(session)
        cards, keys, sources, parents = _render(session, manifest, host)
        for sample in manifest["samples"]:
            retention.assert_usable(session, UUID(sample["asset_id"]), images=True)
        output.mkdir(mode=0o700)
        groups = {"population": manifest["candidate_count"], "random": len(cards),
                  "sample_items": len(cards), "challenge": 0}
        files = mobile.write_pages(cards, output, group_counts=groups)
        for row in files:
            path = output / row["file"]
            for sample in manifest["samples"]:
                retention.assert_usable(session, UUID(sample["asset_id"]), images=True)
            content = _page(path.read_text("utf-8"))
            validate_html(content, range(row["first"], row["last"] + 1),
                          limit=mobile._page_limit(row["last"] - row["first"] + 1),
                          style=mobile.STYLE)
            path.write_bytes(content.encode())
            row.update(bytes=len(content.encode()), sha256=_sha(content.encode()))
        rid = uuid4()
        mapping = {"format": TEMPLATE, "presentation_run_id": str(rid), "keys": keys,
                   "files": files, "image_count": len(cards)}
        (output / "number-map.json").write_bytes(_json(mapping))
        (output / "evaluation-manifest.json").write_bytes(raw)
        paths = {p.name: str(p) for p in output.iterdir()}
        parameters = {"kind": "issue180_presentation", "template": TEMPLATE, "host": host,
                      "asset_ids": [r["asset_id"] for r in manifest["samples"]],
                      "files": {n: _sha(Path(p).read_bytes()) for n, p in paths.items()},
                      "sources": sources, "manifest_sha256": expected_sha}
        now = session.scalar(select(func.clock_timestamp()))
        assets = [session.get(Asset, UUID(aid)) for aid in parameters["asset_ids"]]
        session.add(ProcessingRun(
            id=rid, stage="review",
            license_class=combine_license(*(a.license_class for a in assets)),
            config_hash=segment._digest(parameters), parameters=parameters, output_paths=paths,
            code_version=TEMPLATE, taxonomy_version=assets[0].taxonomy_version, node=host,
            started_at=now, finished_at=now))
        session.flush()
        session.add_all(ProcessingRunInput(run_id=rid, input_run_id=p) for p in sorted(parents))
        for sample in manifest["samples"]:
            for name, path in paths.items():
                page = next((r for r in files if r["file"] == name), None)
                if page is None or page["first"] <= sample["number"] <= page["last"]:
                    retention.register_file(session, UUID(sample["asset_id"]), host,
                                            path, "image_bundle")
    validate_delivery(db, output, rid)
    return mapping


def validate_delivery(db, directory, presentation_run_id):
    """DB固定SHA・入力依存・根拠を再照合しHTML全体を再生成する。書込みは行わない。"""
    directory = Path(directory)
    with Session(db) as session, session.begin():
        retention.lock(session)
        run = session.get(ProcessingRun, UUID(str(presentation_run_id)))
        if (run is None or run.parameters.get("kind") != "issue180_presentation"
                or run.parameters.get("template") != TEMPLATE or not run.finished_at
                or segment._digest(run.parameters) != run.config_hash):
            raise ValueError("DB固定の評価提示runがありません")
        parameters = run.parameters
        for aid in parameters["asset_ids"]:
            retention.assert_usable(session, UUID(aid), images=True)
        raw_files = {}
        for name, sha in parameters["files"].items():
            for aid in parameters["asset_ids"]:
                retention.assert_usable(session, UUID(aid), images=True)
            if Path(name).name != name:
                raise ValueError("提示物のファイル名が不正です")
            raw_files[name] = (directory / name).read_bytes()
            if _sha(raw_files[name]) != sha:
                raise ValueError("提示物がDB固定SHAと一致しません")
        manifest = json.loads(raw_files["evaluation-manifest.json"])
        mapping = json.loads(raw_files["number-map.json"])
        if mapping["presentation_run_id"] != str(run.id):
            raise ValueError("番号対応と提示runが一致しません")
        cards, keys, sources, parents = _render(session, manifest, parameters["host"])
        stored = set(session.scalars(select(ProcessingRunInput.input_run_id).where(
            ProcessingRunInput.run_id == run.id)))
        if sources != parameters["sources"] or parents != stored or keys != mapping["keys"]:
            raise ValueError("提示物の独立根拠・依存・領域対応が一致しません")
        groups = {"population": manifest["candidate_count"], "random": len(cards),
                  "sample_items": len(cards), "challenge": 0}
        numbers = []
        for row in mapping["files"]:
            numbers.extend(range(row["first"], row["last"] + 1))
            expected = _page(mobile.page(cards[row["first"] - 1:row["last"]], row["first"],
                                        row["last"], len(cards), groups,
                                        legend=mobile._legend(cards))).encode()
            actual = raw_files[row["file"]]
            if actual != expected:
                raise ValueError("提示HTML全体の再生成とbyteが一致しません")
            validate_html(actual.decode(), range(row["first"], row["last"] + 1),
                          limit=mobile._page_limit(row["last"] - row["first"] + 1),
                          style=mobile.STYLE)
        if numbers != list(range(1, len(cards) + 1)):
            raise ValueError("提示ページの番号に欠落・重複があります")
    return mapping


def parse_reply(text, keys):
    """全領域への三値回答を読み、省略・重複・未確認・未知キーを拒否する。"""
    lines = text.strip().splitlines()
    if not lines or lines.pop(0) != "全画像・全提示領域確認済み":
        raise ValueError("全画像・全提示領域の明示確認が必要です")
    answers = {}
    for line in lines:
        match = re.fullmatch(r"([^ :]+): (正しい|誤り|曖昧)(?:；(.*))?", line)
        if match is None or match[1] in answers or match[1] not in keys:
            raise ValueError("領域回答の形式・キー・重複が不正です")
        answers[match[1]] = {"verdict": match[2], "reason": match[3] or ""}
    if set(answers) != set(keys):
        raise ValueError("領域回答が欠落しています")
    return answers


def record_reply(db, directory, presentation_run_id, text, output):
    """評価回答だけを提示runへ結び付け追記する。画像採否・既存runは更新しない。"""
    mapping = validate_delivery(db, directory, presentation_run_id)
    answers = parse_reply(text, mapping["keys"])
    with Session(db) as session, session.begin():
        retention.lock(session)
        presentation = session.get(ProcessingRun, UUID(mapping["presentation_run_id"]))
        for aid in presentation.parameters["asset_ids"]:
            retention.assert_usable(session, UUID(aid), images=True)
        output = Path(output)
        mobile._private_output(output)
        with output.open("xb") as stream:
            stream.write(_json(answers))
        parameters = {"kind": "issue180_region_reply", "presentation_run_id": str(presentation.id),
                      "reply_sha256": _sha(text.encode()), "answers": answers,
                      "result_sha256": segment._hash(output)}
        now = session.scalar(select(func.clock_timestamp()))
        run = ProcessingRun(stage="review", license_class=presentation.license_class,
                            config_hash=segment._digest(parameters), parameters=parameters,
                            output_paths={"answers": str(output)}, code_version=TEMPLATE,
                            taxonomy_version=presentation.taxonomy_version,
                            node=socket.gethostname(),
                            started_at=now, finished_at=now)
        session.add(run)
        session.flush()
        session.add(ProcessingRunInput(run_id=run.id, input_run_id=presentation.id))
        for aid in presentation.parameters["asset_ids"]:
            retention.register_file(session, UUID(aid), run.node, output, "image_bundle")
        return run.id
