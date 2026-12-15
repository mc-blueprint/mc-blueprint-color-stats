"""インメモリ4パネル提示画像の描画と人工劣化マスク生成。"""

import io

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from colorstats import review_html

PANEL_SIZE = (768, 576)
HEADER_HEIGHT = 24
OUTLINE_RGB = (255, 96, 0)
BBOX_RGB = (0, 220, 255)
BG_RGB = (24, 24, 24)
MAX_DEGRADED_IOU = 0.70

NEAR_LABEL_SWAPS = {
    "ground_grass": "ground_soil",
    "ground_soil": "ground_grass",
    "rock_face": "rock_scree",
    "rock_scree": "rock_face",
    "path_natural": "sand",
    "sand": "path_natural",
    "tree_trunk": "vegetation_tree_canopy",
    "vegetation_tree_canopy": "tree_trunk",
    "tree": "vegetation_low",
    "vegetation_low": "ground_grass",
    "snow_ice": "sand",
    "water": "ground_soil",
}

FAR_LABEL_SWAPS = {
    "ground_grass": "rock_face",
    "ground_soil": "snow_ice",
    "rock_face": "ground_grass",
    "rock_scree": "water",
    "path_natural": "tree",
    "sand": "tree",
    "tree_trunk": "sand",
    "vegetation_tree_canopy": "rock_scree",
    "tree": "sand",
    "vegetation_low": "rock_face",
    "snow_ice": "tree",
    "water": "tree",
}


def load_prep_rgb(prep_bytes):
    """EXIFを除去し向き補正不要を確認したRGB画像をメモリ上で読み込む。"""
    with Image.open(io.BytesIO(prep_bytes)) as image:
        review_html._image_media(image)
        if image.getexif().get(274, 1) != 1:
            raise ValueError("向き補正が必要な画像は座標一致を確認できません")
        return image.convert("RGB")


def validate_mask(mask, size=None):
    """二値マスクの寸法・値を検証してbool配列へ正規化する。"""
    if isinstance(mask, (bytes, bytearray)):
        with Image.open(io.BytesIO(mask)) as image:
            if image.format != "PNG":
                raise ValueError("maskは二値PNGが必要です")
            values = np.asarray(image)
    else:
        values = np.asarray(mask)
    if values.ndim != 2 or not np.isin(values, [False, True, 0, 255]).all():
        raise ValueError("maskの次元・二値値が不正です")
    if size is not None and values.shape != (size[1], size[0]):
        raise ValueError("maskの座標が画像寸法と一致しません")
    return values != 0


def mask_stats(mask):
    """マスクの面積比と連結成分数を返す。"""
    binary = validate_mask(mask)
    count = int(cv2.connectedComponents(binary.astype(np.uint8), connectivity=8)[0]) - 1
    return {"area_ratio": float(binary.mean()), "connected_components": count}


def render_spotlight(rgb, mask):
    """マスク内部RGBを無変更に保ち、外側を減光して外周輪郭を描画したRGB画像を返す。"""
    binary = validate_mask(mask, rgb.size)
    pixels = np.asarray(rgb, dtype=np.uint8)
    work = pixels.astype(np.float32)
    gray = (0.299 * work[..., 0] + 0.587 * work[..., 1] + 0.114 * work[..., 2])[..., None]
    dimmed = np.clip((gray + 0.5 * (work - gray)) * 0.4, 0, 255).astype(np.uint8)
    result = pixels.copy()
    result[~binary] = dimmed[~binary]
    filter_size = max(5, min(15, (max(rgb.size) // 256) * 2 + 5))
    source = Image.fromarray(binary.astype(np.uint8) * 255, mode="L")
    outer = np.asarray(source.filter(ImageFilter.MaxFilter(filter_size))) != 0
    result[outer & ~binary] = OUTLINE_RGB
    return Image.fromarray(result, mode="RGB")


def _render_binary_panel(binary):
    gray = np.where(binary, 255, 0).astype(np.uint8)
    image = Image.fromarray(np.stack([gray, gray, gray], axis=-1), mode="RGB")
    ys, xs = np.nonzero(binary)
    if len(xs):
        draw = ImageDraw.Draw(image)
        width = max(2, max(binary.shape) // 384)
        draw.rectangle([int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())],
                       outline=BBOX_RGB, width=width)
    return image


def _crop_bounds(binary, size):
    width, height = size
    ys, xs = np.nonzero(binary)
    if not len(xs):
        return (0, 0, width, height)
    x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    margin = max(64, int(round(max(x1 - x0, y1 - y0) * 0.25)))
    return (max(0, x0 - margin), max(0, y0 - margin),
            min(width, x1 + margin), min(height, y1 + margin))


def _fit(image, box_size, *, allow_upscale=False):
    canvas = Image.new("RGB", box_size, BG_RGB)
    scale = min(box_size[0] / image.width, box_size[1] / image.height)
    if not allow_upscale:
        scale = min(1.0, scale)
    target = (max(1, int(round(image.width * scale))), max(1, int(round(image.height * scale))))
    fitted = image.resize(target, Image.Resampling.LANCZOS) if target != image.size else image
    canvas.paste(fitted, ((box_size[0] - fitted.width) // 2, (box_size[1] - fitted.height) // 2))
    return canvas


def _panel_with_title(image, title, panel_size):
    width, height = panel_size
    panel = Image.new("RGB", (width, height), BG_RGB)
    body = _fit(image, (width, height - HEADER_HEIGHT))
    panel.paste(body, (0, HEADER_HEIGHT))
    draw = ImageDraw.Draw(panel)
    draw.rectangle([0, 0, width - 1, HEADER_HEIGHT - 1], fill=(16, 16, 16))
    draw.text((8, 6), title, fill=(240, 240, 240))
    return panel


def render_four_panel(prep_bytes, mask, *, panel_size=PANEL_SIZE):
    """原画像・外側減光＋外周輪郭・二値マスク・拡大Cropの2x2複合PNGバイト列を返す。

    派生画像はディスクへ保存せず、メモリ上のPNGバイト列のみを返す。
    """
    rgb = load_prep_rgb(prep_bytes)
    binary = validate_mask(mask, rgb.size)
    spotlight = render_spotlight(rgb, binary)
    binary_img = _render_binary_panel(binary)

    crop_box = _crop_bounds(binary, rgb.size)
    clean_crop = rgb.crop(crop_box)
    spot_crop = spotlight.crop(crop_box)
    body_h = panel_size[1] - HEADER_HEIGHT
    half_w = panel_size[0] // 2
    pair = Image.new("RGB", (panel_size[0], body_h), BG_RGB)
    pair.paste(_fit(clean_crop, (half_w - 2, body_h), allow_upscale=True), (0, 0))
    pair.paste(_fit(spot_crop, (panel_size[0] - half_w - 2, body_h), allow_upscale=True),
               (half_w + 2, 0))

    panels = [
        _panel_with_title(rgb, "A: Full Original", panel_size),
        _panel_with_title(spotlight, "B: Selected Region (Bright)", panel_size),
        _panel_with_title(binary_img, "C: Binary Mask", panel_size),
        _panel_with_title(pair, "D: Zoomed Detail", panel_size),
    ]
    pw, ph = panel_size
    composite = Image.new("RGB", (pw * 2, ph * 2), BG_RGB)
    composite.paste(panels[0], (0, 0))
    composite.paste(panels[1], (pw, 0))
    composite.paste(panels[2], (0, ph))
    composite.paste(panels[3], (pw, ph))
    stream = io.BytesIO()
    composite.save(stream, format="PNG", optimize=True)
    return stream.getvalue()


def _assert_degraded(original, degraded):
    if not degraded.any() or np.array_equal(original, degraded):
        raise ValueError("人工劣化後のマスクが空または元マスクと同一です")
    union = int((original | degraded).sum())
    iou = int((original & degraded).sum()) / union
    if iou > MAX_DEGRADED_IOU:
        raise ValueError(f"人工劣化の強度が不足しています (IoU={iou:.3f} > {MAX_DEGRADED_IOU})")
    return degraded


def label_swap(label, *, mode="near"):
    """意味的整合性検証のため、提示ラベルを近縁または異種ラベルへ差し替える。"""
    table = NEAR_LABEL_SWAPS if mode == "near" else FAR_LABEL_SWAPS if mode == "far" else None
    if table is None:
        raise ValueError("modeはnearまたはfarを指定してください")
    if label not in table:
        raise ValueError(f"未対応のラベルです: {label}")
    return table[label]


def mask_transplant(mask, donor_mask=None):
    """異領域・背景差替え劣化マスクを返す。劣化不成立時はValueErrorを送出する。"""
    binary = validate_mask(mask)
    if not binary.any():
        raise ValueError("空マスクは人工劣化できません")
    if donor_mask is not None:
        donor = validate_mask(donor_mask, (binary.shape[1], binary.shape[0]))
        return _assert_degraded(binary, donor.copy())
    background = ~binary
    ys, xs = np.nonzero(background)
    if not len(xs):
        raise ValueError("背景差替えに使える非選択画素がありません")
    h, w = binary.shape
    cy, cx = int(ys[len(ys) // 2]), int(xs[len(xs) // 2])
    rh, rw = max(1, h // 6), max(1, w // 6)
    patch = np.zeros_like(binary, dtype=bool)
    patch[max(0, cy - rh):min(h, cy + rh + 1), max(0, cx - rw):min(w, cx + rw + 1)] = True
    patch &= background
    if not patch.any():
        patch[cy, cx] = True
    return _assert_degraded(binary, patch)


def severe_dilation(mask, *, ratio=0.12):
    """画像短辺の指定割合半径で形態学的膨張した過剰検出マスクを返す。"""
    if not (0.0 < ratio < 1.0):
        raise ValueError("ratioは0より大きく1未満である必要があります")
    binary = validate_mask(mask)
    if not binary.any():
        raise ValueError("空マスクは人工劣化できません")
    radius = max(1, int(round(min(binary.shape) * ratio)))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (radius * 2 + 1, radius * 2 + 1))
    dilated = cv2.dilate(binary.astype(np.uint8), kernel) != 0
    return _assert_degraded(binary, dilated)


def partial_crop(mask, *, max_fraction=0.15):
    """元マスク面積の指定割合以下の1局所パッチのみを残した検出漏れマスクを返す。"""
    if not (0.0 < max_fraction < 1.0):
        raise ValueError("max_fractionは0より大きく1未満である必要があります")
    binary = validate_mask(mask)
    ys, xs = np.nonzero(binary)
    total = len(xs)
    if total == 0:
        raise ValueError("空マスクは人工劣化できません")
    limit = int(total * max_fraction)
    if limit < 1:
        raise ValueError("元マスクが小さすぎて指定割合の局所断片化ができません")
    anchor_y, anchor_x = int(ys[0]), int(xs[0])
    dist2 = (ys - anchor_y) ** 2 + (xs - anchor_x) ** 2
    order = np.lexsort((xs, ys, dist2))[:limit]
    cropped = np.zeros_like(binary, dtype=bool)
    cropped[ys[order], xs[order]] = True
    return _assert_degraded(binary, cropped)


def boundary_shift(mask, *, ratio=0.15):
    """元マスクとの重なりが最小となる方向へ平行移動（ゼロ埋め）した劣化マスクを返す。"""
    if not (0.0 < ratio < 1.0):
        raise ValueError("ratioは0より大きく1未満である必要があります")
    binary = validate_mask(mask)
    orig_area = int(binary.sum())
    if orig_area == 0:
        raise ValueError("空マスクは人工劣化できません")
    h, w = binary.shape
    step = max(1, int(round(max(h, w) * ratio)))
    dx = min(w - 1, step)
    dy = min(h - 1, step)
    directions = []
    if dx > 0:
        directions.extend(((0, dx), (0, -dx)))
    if dy > 0:
        directions.extend(((dy, 0), (-dy, 0)))

    best = None
    best_key = None
    for sy, sx in directions:
        shifted = np.zeros_like(binary, dtype=bool)
        src_y = slice(max(0, -sy), h - max(0, sy))
        src_x = slice(max(0, -sx), w - max(0, sx))
        dst_y = slice(max(0, sy), h - max(0, -sy))
        dst_x = slice(max(0, sx), w - max(0, -sx))
        shifted[dst_y, dst_x] = binary[src_y, src_x]
        area = int(shifted.sum())
        if area == 0 or area / orig_area < 0.30:
            continue
        iou = int((binary & shifted).sum()) / int((binary | shifted).sum())
        if iou > MAX_DEGRADED_IOU:
            continue
        key = (iou, -(area / orig_area))
        if best_key is None or key < best_key:
            best_key = key
            best = shifted
    if best is None:
        raise ValueError("境界移動による人工劣化が成立しません")
    return _assert_degraded(binary, best)


def micro_perturbation(mask):
    """安定性対照用の1px形態学的開閉による微小境界摂動マスクを返す。"""
    binary = validate_mask(mask)
    if not binary.any():
        raise ValueError("空マスクは摂動できません")
    kernel = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
    opened = cv2.morphologyEx(binary.astype(np.uint8), cv2.MORPH_OPEN, kernel)
    closed = cv2.morphologyEx(opened, cv2.MORPH_CLOSE, kernel)
    return closed != 0
