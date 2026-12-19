"""Issue #181 対話型HTML検証・点サンプリングUI・領域ブラインドUI・回答パーサ。"""

import base64
import hashlib
import html
import io
import json
import re
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path
from statistics import median

from bench.issue181.privacy import assert_no_leakage
from bench.issue181.spec import (
    POINT_LABEL_RUBRIC,
    POINT_LABELS,
    POINTS_PER_IMAGE,
    TOTAL_IMAGES,
    TOTAL_POINTS,
)
from PIL import Image

INTERACTIVE_CSP = (
    "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; connect-src 'none'; form-action 'none'"
)

_FORBIDDEN_TAGS = {
    "iframe", "object", "embed", "link", "base", "form",
    "audio", "video", "source", "portal",
}
_URL_ATTRS = {"src", "href", "srcset", "action", "formaction", "poster", "ping", "xlink:href"}
_DATA_IMG_RE = re.compile(r"^data:image/(jpeg|png);base64,([A-Za-z0-9+/=]+)$")
_REL_IMG_RE = re.compile(r"^[a-z0-9_-]+/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png)$")
_DATA_URI_INLINE_RE = re.compile(r"data:image/(?:jpeg|png);base64,[A-Za-z0-9+/=]+")
_EXTERNAL_REF_RE = re.compile(
    r"(?:https?:|wss?:|ftp:|"
    r"(?:src|href|action|formaction|poster)\s*=\s*['\"]?\s*//|"
    r"url\(\s*['\"]?\s*//|"
    r"\bfetch\s*\(|\bXMLHttpRequest\b|\bWebSocket\b|\bsendBeacon\b|"
    r"\bEventSource\b|\bimport\s*\(|\bWorker\s*\()",
    re.IGNORECASE,
)

POINT_HEADER = "全48画像・全1200標本点確認済み"
_POINT_LINE_RE = re.compile(
    r"^(P(?:0[1-9]|[1-3][0-9]|4[0-8])-(?:0[1-9]|1[0-9]|2[0-5])): "
    r"(tree|rock_face|rock_scree|other_ground|sky|artificial_or_person|ambiguous)$"
)

REGION_HEADER = "全提示ユニット確認済み（全件明記）"
_REGION_LINE_RE = re.compile(
    r"^(U[0-9]{3}): (正しい|誤り|曖昧)(?:；([^\r\n\u2028\u2029]*))?$"
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _InteractiveHTMLInspector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_head = False
        self.has_csp = False
        self.images = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "head":
            self.in_head = True
        if tag_l in _FORBIDDEN_TAGS:
            self.errors.append(f"禁止タグが含まれています: <{tag_l}>")
        if tag_l == "meta":
            http_equiv = attr_map.get("http-equiv", "").strip().lower()
            if http_equiv == "refresh":
                self.errors.append("meta refresh は禁止されています")
            if http_equiv == "content-security-policy" and self.in_head:
                if attr_map.get("content", "").strip() == INTERACTIVE_CSP:
                    self.has_csp = True
        if tag_l == "script" and "src" in attr_map:
            self.errors.append("外部スクリプト src は禁止されています")
        for attr_name in attr_map:
            if attr_name in _URL_ATTRS and not (tag_l == "img" and attr_name == "src"):
                self.errors.append(f"禁止されたURL属性です: <{tag_l} {attr_name}>")
        if tag_l == "img":
            self.images.append((attr_map.get("src", ""), attr_map.get("data-sha256", "")))

    def handle_endtag(self, tag):
        if tag.lower() == "head":
            self.in_head = False


def _verify_image_bytes(raw: bytes, expected_sha: str, label: str) -> None:
    if not expected_sha or _sha256(raw) != expected_sha:
        raise ValueError(f"画像のdata-sha256が一致しません: {label}")
    with Image.open(io.BytesIO(raw)) as img:
        img.verify()


def validate_interactive_html(html_text: str, bundle_dir, *, extra_forbidden_users=()) -> int:
    """計画§3.4.2の対話型HTML専用CSP・外部参照ゼロ・画像SHA整合検査を実施する。

    検査通過時は検証済み<img>件数を返し、違反時はValueErrorを送出する。
    """
    inspector = _InteractiveHTMLInspector()
    inspector.feed(html_text)
    inspector.close()

    if not inspector.has_csp:
        raise ValueError("head内に必須のContent-Security-Policyメタタグがありません")
    if inspector.errors:
        raise ValueError("; ".join(inspector.errors))

    bundle_root = Path(bundle_dir).resolve()
    for src, expected_sha in inspector.images:
        data_match = _DATA_IMG_RE.fullmatch(src)
        if data_match:
            try:
                raw = base64.b64decode(data_match.group(2), validate=True)
            except ValueError as error:
                raise ValueError("data URIのBase64デコードに失敗しました") from error
            _verify_image_bytes(raw, expected_sha, "data-uri")
            continue
        if ".." in src or not _REL_IMG_RE.fullmatch(src):
            raise ValueError(f"許可されていない画像srcです: {src}")
        resolved = (bundle_root / src).resolve()
        if not resolved.is_relative_to(bundle_root) or not resolved.is_file():
            raise ValueError(f"画像パスがバンドル外または未存在です: {src}")
        _verify_image_bytes(resolved.read_bytes(), expected_sha, src)

    sanitized = _DATA_URI_INLINE_RE.sub("__DATA_IMAGE_URI__", html_text)
    if _EXTERNAL_REF_RE.search(sanitized):
        raise ValueError("外部プロトコル・プロトコル相対参照・通信APIが検出されました")
    assert_no_leakage(sanitized, extra_forbidden_users=extra_forbidden_users)

    return len(inspector.images)


def _encode_prep_data_uri(
    prep_bytes: bytes, *, expected_width: int, expected_height: int
) -> tuple[str, str]:
    with Image.open(io.BytesIO(prep_bytes)) as img:
        fmt = (img.format or "").upper()
        if fmt == "JPEG":
            media = "jpeg"
        elif fmt == "PNG":
            media = "png"
        else:
            raise ValueError(f"prep画像の形式はJPEG/PNGのみ許可されます: {fmt}")
        if img.size != (expected_width, expected_height):
            raise ValueError(
                f"prep実寸{img.size}が指定寸法{(expected_width, expected_height)}と一致しません"
            )
        if img.getexif().get(274, 1) != 1:
            raise ValueError("prep画像のEXIF orientationは1である必要があります")
        img.verify()
    sha = _sha256(prep_bytes)
    uri = f"data:image/{media};base64," + base64.b64encode(prep_bytes).decode("ascii")
    return uri, sha


def build_point_review_html(items, bundle_dir, *, title="Issue #181 点サンプリング注釈") -> str:
    """原画像ブラインド点サンプリング入力UIの単一HTMLを生成し、外部参照ゼロを検証する。

    items要素: display_id, prep_bytes, raw_relpath, raw_sha256, width, height, points
    """
    payload_items = []
    img_tags = []
    for item in items:
        display_id = item["display_id"]
        uri, prep_sha = _encode_prep_data_uri(
            item["prep_bytes"],
            expected_width=int(item["width"]),
            expected_height=int(item["height"]),
        )
        raw_rel = item["raw_relpath"]
        raw_sha = item["raw_sha256"]
        img_tags.append(
            f'<img id="prep-{html.escape(display_id)}" class="prep-src" '
            f'src="{uri}" data-sha256="{prep_sha}" alt="{html.escape(display_id)}">'
        )
        img_tags.append(
            f'<img id="raw-{html.escape(display_id)}" class="raw-ref" '
            f'src="{html.escape(raw_rel)}" data-sha256="{raw_sha}" '
            f'loading="lazy" alt="参考原画像 {html.escape(display_id)}">'
        )
        payload_items.append({
            "id": display_id,
            "w": int(item["width"]),
            "h": int(item["height"]),
            "points": [
                {"idx": int(p["point_index"]), "x": int(p["x"]), "y": int(p["y"])}
                for p in item["points"]
            ],
        })

    rubric_rows = "".join(
        f'<tr><td><kbd>{html.escape(key)}</kbd></td>'
        f'<td><code>{html.escape(lbl)}</code></td>'
        f'<td>{html.escape(jp)}</td><td>{html.escape(desc)}</td></tr>'
        for lbl in POINT_LABELS
        for jp, key, desc in (POINT_LABEL_RUBRIC[lbl],)
    )
    total_points = sum(len(it["points"]) for it in payload_items)
    header_line = (
        POINT_HEADER
        if len(payload_items) == TOTAL_IMAGES and total_points == TOTAL_POINTS
        else f"全{len(payload_items)}画像・全{total_points}標本点確認済み"
    )
    data_json = json.dumps(payload_items, ensure_ascii=False, separators=(",", ":"))
    labels_json = json.dumps(list(POINT_LABELS), ensure_ascii=False)
    header_json = json.dumps(header_line, ensure_ascii=False)

    html_text = f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{INTERACTIVE_CSP}">
<title>{html.escape(title)}</title>
<style>
body {{ font-family: sans-serif; margin: 12px; background: #141414; color: #eee; }}
.hidden-store {{ display: none; }}
.bar {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 8px; }}
button {{ padding: 6px 10px; cursor: pointer; }}
button.active {{ outline: 2px solid #ff9800; font-weight: bold; }}
.workspace {{ display: flex; gap: 16px; align-items: flex-start; flex-wrap: wrap; }}
canvas {{ border: 1px solid #555; cursor: crosshair; image-rendering: pixelated; }}
#loupe {{ width: 160px; height: 160px; border: 1px solid #888; }}
.raw-box img {{ max-width: 480px; max-height: 480px; border: 1px solid #444; }}
table.rubric {{ border-collapse: collapse; font-size: 12px; margin-bottom: 10px; }}
table.rubric td, table.rubric th {{ border: 1px solid #444; padding: 3px 6px; }}
textarea {{ width: 100%; height: 140px; font-family: monospace; }}
</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
<table class="rubric">
<tr><th>キー</th><th>ID</th><th>分類</th><th>判定基準</th></tr>
{rubric_rows}
</table>
<div class="bar">
<button id="prev-btn" type="button">前へ</button>
<span id="img-status"></span>
<button id="next-btn" type="button">次へ</button>
<span id="progress"></span>
<button id="fill-btn" type="button">現在の画像の未入力点を選択中ラベルで一括充填</button>
<button id="export-btn" type="button" disabled>回答テキスト生成（全点入力後に有効）</button>
</div>
<div class="bar" id="label-buttons"></div>
<div class="workspace">
<div><canvas id="canvas"></canvas></div>
<div><div>4x ルーペ</div><canvas id="loupe" width="160" height="160"></canvas></div>
<div class="raw-box"><div>参考原画像（全体確認用）</div><div id="raw-slot"></div></div>
</div>
<textarea id="output" readonly placeholder="全点入力後に回答テキストを生成してください"></textarea>
<div class="hidden-store">{"".join(img_tags)}</div>
<script>
const ITEMS = {data_json};
const LABELS = {labels_json};
const HEADER = {header_json};
const COLORS = {{
  tree: "#00e676", rock_face: "#ff5252", rock_scree: "#ffab40",
  other_ground: "#8d6e63", sky: "#40c4ff", artificial_or_person: "#e040fb",
  ambiguous: "#ffff00"
}};
const KEY_MAP = {{
  "1": "tree", "2": "rock_face", "3": "rock_scree",
  "4": "other_ground", "5": "sky", "6": "artificial_or_person", "0": "ambiguous"
}};
const answers = {{}};
let currentIdx = 0;
let lastRawId = null;
let activeLabel = "tree";
let dragging = false;
const canvas = document.getElementById("canvas");
const ctx = canvas.getContext("2d", {{ willReadFrequently: true }});
const loupe = document.getElementById("loupe");
const lctx = loupe.getContext("2d");
const totalPoints = ITEMS.reduce((a, it) => a + it.points.length, 0);

function pointKey(itemId, idx) {{
  return itemId + "-" + String(idx).padStart(2, "0");
}}

function updateProgress() {{
  const done = Object.keys(answers).length;
  document.getElementById("progress").textContent = "入力済み: " + done + " / " + totalPoints;
  document.getElementById("export-btn").disabled = (done !== totalPoints);
}}

function renderButtons() {{
  const box = document.getElementById("label-buttons");
  box.innerHTML = "";
  LABELS.forEach((lbl) => {{
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = lbl;
    btn.style.borderLeft = "6px solid " + COLORS[lbl];
    if (lbl === activeLabel) btn.classList.add("active");
    btn.addEventListener("click", () => {{ activeLabel = lbl; renderButtons(); }});
    box.appendChild(btn);
  }});
}}

function drawCurrent() {{
  const item = ITEMS[currentIdx];
  const st = item.id + " (" + (currentIdx + 1) + "/" + ITEMS.length + ")";
  document.getElementById("img-status").textContent = st;
  const img = document.getElementById("prep-" + item.id);
  canvas.width = item.w;
  canvas.height = item.h;
  ctx.drawImage(img, 0, 0, item.w, item.h);
  item.points.forEach((pt) => {{
    const k = pointKey(item.id, pt.idx);
    const val = answers[k];
    const col = val ? COLORS[val] : "#ffffff";
    ctx.strokeStyle = "#000000";
    ctx.lineWidth = 3;
    ctx.beginPath(); ctx.arc(pt.x + 0.5, pt.y + 0.5, 6, 0, Math.PI * 2); ctx.stroke();
    ctx.strokeStyle = col;
    ctx.lineWidth = 1.5;
    ctx.beginPath(); ctx.arc(pt.x + 0.5, pt.y + 0.5, 6, 0, Math.PI * 2); ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(pt.x - 10, pt.y + 0.5); ctx.lineTo(pt.x - 2, pt.y + 0.5);
    ctx.moveTo(pt.x + 3, pt.y + 0.5); ctx.lineTo(pt.x + 11, pt.y + 0.5);
    ctx.moveTo(pt.x + 0.5, pt.y - 10); ctx.lineTo(pt.x + 0.5, pt.y - 2);
    ctx.moveTo(pt.x + 0.5, pt.y + 3); ctx.lineTo(pt.x + 0.5, pt.y + 11);
    ctx.stroke();
  }});
  if (lastRawId !== item.id) {{
    const rawSlot = document.getElementById("raw-slot");
    rawSlot.innerHTML = "";
    const rawImg = document.getElementById("raw-" + item.id);
    if (rawImg) {{
      const clone = rawImg.cloneNode(true);
      clone.removeAttribute("id");
      rawSlot.appendChild(clone);
    }}
    lastRawId = item.id;
  }}
  updateProgress();
}}

function drawLoupe(px, py, snapPt) {{
  const item = ITEMS[currentIdx];
  const img = document.getElementById("prep-" + item.id);
  const off = document.createElement("canvas");
  off.width = item.w; off.height = item.h;
  const octx = off.getContext("2d");
  octx.drawImage(img, 0, 0, item.w, item.h);
  const tx = snapPt ? snapPt.x : Math.max(0, Math.min(item.w - 1, Math.floor(px)));
  const ty = snapPt ? snapPt.y : Math.max(0, Math.min(item.h - 1, Math.floor(py)));
  const lw = Math.min(40, item.w);
  const lh = Math.min(40, item.h);
  const sx = Math.max(0, Math.min(item.w - lw, tx - Math.floor(lw / 2)));
  const sy = Math.max(0, Math.min(item.h - lh, ty - Math.floor(lh / 2)));
  lctx.imageSmoothingEnabled = false;
  lctx.clearRect(0, 0, 160, 160);
  lctx.drawImage(off, sx, sy, lw, lh, 0, 0, 160, 160);
  const scaleX = 160 / lw;
  const scaleY = 160 / lh;
  lctx.strokeStyle = "#ff0000";
  lctx.strokeRect((tx - sx) * scaleX, (ty - sy) * scaleY, scaleX, scaleY);
}}

function hitPoint(ev) {{
  const rect = canvas.getBoundingClientRect();
  const x = (ev.clientX - rect.left) * (canvas.width / rect.width);
  const y = (ev.clientY - rect.top) * (canvas.height / rect.height);
  const item = ITEMS[currentIdx];
  let best = null; let bestD = 144;
  item.points.forEach((pt) => {{
    const d = (pt.x - x) * (pt.x - x) + (pt.y - y) * (pt.y - y);
    if (d <= bestD) {{ bestD = d; best = pt; }}
  }});
  drawLoupe(x, y, best);
  return best;
}}

canvas.addEventListener("mousedown", (ev) => {{
  dragging = true;
  const pt = hitPoint(ev);
  if (pt) {{ answers[pointKey(ITEMS[currentIdx].id, pt.idx)] = activeLabel; drawCurrent(); }}
}});
canvas.addEventListener("mousemove", (ev) => {{
  const pt = hitPoint(ev);
  if (dragging && pt) {{
    answers[pointKey(ITEMS[currentIdx].id, pt.idx)] = activeLabel;
    drawCurrent();
  }}
}});
window.addEventListener("mouseup", () => {{ dragging = false; }});
document.addEventListener("keydown", (ev) => {{
  if (KEY_MAP[ev.key]) {{ activeLabel = KEY_MAP[ev.key]; renderButtons(); }}
}});
document.getElementById("prev-btn").addEventListener("click", () => {{
  if (currentIdx > 0) {{ currentIdx -= 1; drawCurrent(); }}
}});
document.getElementById("next-btn").addEventListener("click", () => {{
  if (currentIdx + 1 < ITEMS.length) {{ currentIdx += 1; drawCurrent(); }}
}});
document.getElementById("fill-btn").addEventListener("click", () => {{
  const item = ITEMS[currentIdx];
  item.points.forEach((pt) => {{
    const k = pointKey(item.id, pt.idx);
    if (!answers[k]) answers[k] = activeLabel;
  }});
  drawCurrent();
}});
document.getElementById("export-btn").addEventListener("click", () => {{
  const lines = [HEADER];
  ITEMS.forEach((item) => {{
    item.points.forEach((pt) => {{
      const k = pointKey(item.id, pt.idx);
      lines.push(k + ": " + answers[k]);
    }});
  }});
  document.getElementById("output").value = lines.join("\\n") + "\\n";
}});
window.addEventListener("load", () => {{ renderButtons(); drawCurrent(); }});
</script>
</body>
</html>
"""
    validate_interactive_html(html_text, bundle_dir)
    return html_text


def parse_point_answers(text: str) -> dict[str, str]:
    """計画§3.4.4の厳密構文で1,200点回答を読み取り、欠落・重複・不正キーを拒否する。"""
    if text.startswith("\ufeff"):
        raise ValueError("点回答ファイルにBOMは許可されません")
    lines = text.strip("\n").split("\n") if text.strip("\n") else []
    if not lines or lines[0] != POINT_HEADER:
        raise ValueError(f"点回答の先頭宣言行が一致しません: {POINT_HEADER}")
    answers = {}
    for line in lines[1:]:
        match = _POINT_LINE_RE.fullmatch(line)
        if match is None:
            raise ValueError(f"点回答の行書式または範囲が不正です: {line}")
        key, label = match.group(1), match.group(2)
        if key in answers:
            raise ValueError(f"点回答キーが重複しています: {key}")
        answers[key] = label
    expected_keys = {
        f"P{img:02d}-{pt:02d}"
        for img in range(1, TOTAL_IMAGES + 1)
        for pt in range(1, POINTS_PER_IMAGE + 1)
    }
    if set(answers) != expected_keys:
        missing = len(expected_keys - set(answers))
        raise ValueError(f"点回答が欠落または過多です（不足={missing}）")
    return answers


def summarize_point_truth(
    answers: dict[str, str],
    point_keys: dict[str, dict],
    *,
    plan_sha256: str,
    point_grid_sha256: str,
    point_answers_sha256: str,
) -> dict:
    """計画§7.2.1の point-truth-summary-181.json を集計し異常停止ガードを判定する。"""
    if set(answers) != set(point_keys):
        raise ValueError("点回答とpoint_keysのキー集合が一致しません")
    counts_overall = Counter(answers.values())
    counts_by_stratum = defaultdict(Counter)
    tree_pos_by_image = defaultdict(int)
    images = set()

    for key, label in answers.items():
        meta = point_keys[key]
        stratum = meta["stratum"]
        img_num = int(meta["image_number"])
        images.add(img_num)
        counts_by_stratum[stratum][label] += 1
        if label == "tree":
            tree_pos_by_image[img_num] += 1

    total_points = len(answers)
    ambiguous_points = counts_overall["ambiguous"]
    tree_pos = counts_overall["tree"]
    tree_neg = total_points - tree_pos - ambiguous_points
    guard_passed = (
        ambiguous_points * 1000 <= 200 * total_points
        and tree_pos >= 100
        and tree_neg > 0
    )
    tree_counts = [tree_pos_by_image[i] for i in sorted(images)]
    summary = {
        "schema_version": "issue181-point-truth-summary-v1",
        "plan_sha256": plan_sha256,
        "point_grid_sha256": point_grid_sha256,
        "point_answers_sha256": point_answers_sha256,
        "total_images": len(images),
        "points_per_image": total_points // len(images) if images else 0,
        "total_points": total_points,
        "counts_overall": {lbl: counts_overall.get(lbl, 0) for lbl in POINT_LABELS},
        "counts_by_stratum": {
            stratum: {lbl: counts_by_stratum[stratum].get(lbl, 0) for lbl in POINT_LABELS}
            for stratum in sorted(counts_by_stratum)
        },
        "per_image_tree_pos_distribution": {
            "images_with_tree": sum(1 for c in tree_counts if c > 0),
            "min": min(tree_counts) if tree_counts else 0,
            "median": float(median(tree_counts)) if tree_counts else 0.0,
            "max": max(tree_counts) if tree_counts else 0,
        },
        "ambiguity_guard": {
            "ambiguous_points": ambiguous_points,
            "max_allowed": (200 * total_points) // 1000,
            "tree_positive_points": tree_pos,
            "min_required": 100,
            "tree_negative_points": tree_neg,
            "passed": guard_passed,
        },
    }
    return assert_no_leakage(summary)


def build_region_review_html(
    units, bundle_dir, *, title="Issue #181 最終領域ブラインド目視"
) -> str:
    """重複排除済み最終領域ユニットのブラインド3値目視HTMLを生成・検証する。

    units要素: unit_id (U001..), label, panel_relpath, panel_sha256
    """
    cards = []
    unit_ids = []
    for unit in units:
        uid = unit["unit_id"]
        if not re.fullmatch(r"U[0-9]{3}", uid):
            raise ValueError(f"ユニットID形式が不正です: {uid}")
        unit_ids.append(uid)
        cards.append(
            f'<article class="card" data-uid="{uid}">'
            f'<h2>{uid} — role: <code>{html.escape(unit["label"])}</code></h2>'
            f'<img src="{html.escape(unit["panel_relpath"])}" '
            f'data-sha256="{html.escape(unit["panel_sha256"])}" loading="lazy" alt="{uid}">'
            f'<div class="controls">'
            f'<button type="button" data-uid="{uid}" data-v="正しい">正しい</button>'
            f'<button type="button" data-uid="{uid}" data-v="誤り">誤り</button>'
            f'<button type="button" data-uid="{uid}" data-v="曖昧">曖昧</button>'
            f'<input type="text" data-reason="{uid}" placeholder="理由（任意）">'
            f'</div></article>'
        )

    uids_json = json.dumps(unit_ids, ensure_ascii=False)
    header_json = json.dumps(REGION_HEADER, ensure_ascii=False)
    html_text = f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{INTERACTIVE_CSP}">
<title>{html.escape(title)}</title>
<style>
body {{ font-family: sans-serif; margin: 12px; background: #141414; color: #eee; }}
.card {{ border: 1px solid #444; padding: 10px; margin-bottom: 14px; }}
.card img {{ max-width: 100%; display: block; margin-bottom: 8px; }}
.controls {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
button.selected {{ outline: 2px solid #ff9800; font-weight: bold; }}
textarea {{ width: 100%; height: 140px; font-family: monospace; }}
</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
<p>各ユニットについて「正しい／誤り／曖昧」を選択してください（理由記載は任意）。全件入力後に回答を生成できます。</p>
<div><span id="status"></span>
<button id="export-btn" type="button" disabled>回答生成</button></div>
<textarea id="output" readonly></textarea>
{"".join(cards)}
<script>
const UIDS = {uids_json};
const HEADER = {header_json};
const verdicts = {{}};
function update() {{
  const n = Object.keys(verdicts).length;
  document.getElementById("status").textContent = "入力済み: " + n + " / " + UIDS.length;
  document.getElementById("export-btn").disabled = (n !== UIDS.length);
}}
document.querySelectorAll("button[data-uid]").forEach((btn) => {{
  btn.addEventListener("click", () => {{
    const uid = btn.dataset.uid;
    verdicts[uid] = btn.dataset.v;
    document.querySelectorAll('button[data-uid="' + uid + '"]').forEach((b) => {{
      b.classList.toggle("selected", b === btn);
    }});
    update();
  }});
}});
document.getElementById("export-btn").addEventListener("click", () => {{
  const lines = [HEADER];
  UIDS.forEach((uid) => {{
    const reason = (document.querySelector('input[data-reason="' + uid + '"]').value || "").trim();
    lines.push(uid + ": " + verdicts[uid] + (reason ? "；" + reason : ""));
  }});
  document.getElementById("output").value = lines.join("\\n") + "\\n";
}});
update();
</script>
</body>
</html>
"""
    validate_interactive_html(html_text, bundle_dir)
    return html_text


def parse_region_answers(text: str, expected_unit_ids) -> dict[str, dict[str, str]]:
    """計画§6.2の領域ブラインド3値回答（理由任意）を検証し辞書で返す。"""
    if text.startswith("\ufeff"):
        raise ValueError("領域回答ファイルにBOMは許可されません")
    lines = text.strip("\n").split("\n") if text.strip("\n") else []
    if not lines or lines[0] != REGION_HEADER:
        raise ValueError(f"領域回答の先頭宣言行が一致しません: {REGION_HEADER}")
    answers = {}
    expected = set(expected_unit_ids)
    for line in lines[1:]:
        match = _REGION_LINE_RE.fullmatch(line)
        if match is None:
            raise ValueError(f"領域回答の書式が不正です: {line}")
        uid, verdict, reason = match.group(1), match.group(2), match.group(3) or ""
        if uid in answers or uid not in expected:
            raise ValueError(f"領域回答のユニットIDが重複または未知です: {uid}")
        answers[uid] = {"verdict": verdict, "reason": reason}
    if set(answers) != expected:
        raise ValueError("領域回答が欠落しています")
    return answers
