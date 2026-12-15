"""Issue #181 決定論的標本抽選（非侵食2段クエリ・除外・作者上限）と5x5点格子生成。"""

import hashlib
import re
from collections import defaultdict

from bench.issue181.spec import (
    GRID_SIZE,
    MIN_POOL_PER_STRATUM,
    POINT_SEED,
    SAMPLE_SEED,
    SAMPLES_PER_STRATUM,
    STRATA_PRIORITY,
    STRATA_SORTED,
    STRATUM_EXCLUDE_WORDS,
    UI_ORDER_SEED,
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_UNKNOWN_ARTISTS = {"", "unknown", "unknown author", "anonymous", "unidentified"}


def _compile_exclude_pattern(words):
    escaped = "|".join(re.escape(w) for w in words)
    return re.compile(rf"\b(?:{escaped})\b", re.IGNORECASE)


_EXCLUDE_PATTERNS = {
    stratum: _compile_exclude_pattern(words)
    for stratum, words in STRATUM_EXCLUDE_WORDS.items()
}


def is_excluded_by_keywords(stratum, title, categories=()):
    """タイトル＋非隠しカテゴリに対し_→空白正規化後の英単語境界一致で除外判定する。"""
    pattern = _EXCLUDE_PATTERNS[stratum]
    parts = [title or "", *(categories or ())]
    normalized = " ".join(p.replace("_", " ") for p in parts if p)
    return bool(pattern.search(normalized))


def normalize_artist(artist):
    """HTMLタグ除去・連続空白正規化・小文字化した作者名文字列を返す。"""
    text = _HTML_TAG_RE.sub(" ", artist or "")
    return _WHITESPACE_RE.sub(" ", text).strip().lower()


def author_key(candidate):
    """撮影者上限用の決定論的キー。作者不明・PDのみの場合は候補固有キーを返す。"""
    normalized = normalize_artist(candidate.get("artist"))
    cid = candidate["canonical_source_id"]
    if normalized in _UNKNOWN_ARTISTS or candidate.get("is_pd_without_named_author"):
        return f"__unknown__:{cid}"
    return f"author:{normalized}"


def rank_hash(stratum, canonical_source_id, *, seed=SAMPLE_SEED):
    """決定論的層内順位ハッシュ SHA-256(f"{seed}:{stratum}:{canonical_source_id}")。"""
    return hashlib.sha256(f"{seed}:{stratum}:{canonical_source_id}".encode()).hexdigest()


def is_excluded_candidate(candidate, exclusion):
    """抽選前4キー（canonical_source_id/source_url/image_url/sha1）のいずれかで除外判定。"""
    cid = candidate.get("canonical_source_id")
    if cid and cid in exclusion.get("canonical_source_ids", ()):
        return True
    native_id = candidate.get("native_id")
    if native_id and native_id in exclusion.get("native_ids", ()):
        return True
    for field, key in (
        ("source_url", "source_urls"),
        ("image_url", "image_urls"),
        ("sha1", "sha1s"),
    ):
        val = candidate.get(field)
        if val and val in exclusion.get(key, ()):
            return True
    return False


def _apply_author_cap(stratum, items, *, max_per_author=2, seed=SAMPLE_SEED):
    ordered = sorted(
        items,
        key=lambda c: (rank_hash(stratum, c["canonical_source_id"], seed=seed),
                       c["canonical_source_id"]),
    )
    counts = defaultdict(int)
    kept = []
    for item in ordered:
        key = author_key(item)
        if counts[key] >= max_per_author:
            continue
        counts[key] += 1
        kept.append(item)
    return kept


def _filter_pass(candidates_by_stratum, exclusion, *, locked_ids=()):
    """除外集合・単語境界除外を通過した候補を (stratum -> {cid: candidate}) で返す。"""
    locked = set(locked_ids)
    filtered = {s: {} for s in STRATA_PRIORITY}
    for stratum, items in candidates_by_stratum.items():
        if stratum not in filtered:
            raise ValueError(f"未知の層です: {stratum}")
        for item in items:
            cid = item["canonical_source_id"]
            if cid in locked or is_excluded_candidate(item, exclusion):
                continue
            if is_excluded_by_keywords(stratum, item.get("title", ""), item.get("categories", ())):
                continue
            filtered[stratum].setdefault(cid, item)
    return filtered


def _assign_unique_strata(filtered_by_stratum, strata_order=STRATA_PRIORITY):
    """帰属優先順 1→6 で複数層重複ヒットを最上位の1層のみへ帰属させる。"""
    seen = set()
    assigned = {s: [] for s in strata_order}
    for stratum in strata_order:
        for cid, item in filtered_by_stratum.get(stratum, {}).items():
            if cid in seen:
                continue
            seen.add(cid)
            assigned[stratum].append(item)
    return assigned


def select_stratified_pools(
    pass1_by_stratum,
    *,
    pass2_by_stratum=None,
    exclusion=None,
    seed=SAMPLE_SEED,
    samples_per_stratum=SAMPLES_PER_STRATUM,
    min_pool_per_stratum=MIN_POOL_PER_STRATUM,
):
    """計画§2.1の非侵食2段クエリ帰属・作者上限・決定論的順位付けを実行する。

    第1パス通過層（>= min_pool_per_stratum）の既確定IDは第2パスで保護され侵食されない。
    最終有効プールがいずれかの層で min_pool_per_stratum 未満なら ValueError を送出する。
    """
    exclusion = exclusion or {}
    filtered1 = _filter_pass(pass1_by_stratum, exclusion)
    assigned1 = _assign_unique_strata(filtered1)
    pools = {
        s: _apply_author_cap(s, assigned1[s], seed=seed)
        for s in STRATA_PRIORITY
    }

    short_strata = [s for s in STRATA_PRIORITY if len(pools[s]) < min_pool_per_stratum]
    if short_strata and pass2_by_stratum:
        locked_ids = {
            item["canonical_source_id"]
            for s in STRATA_PRIORITY
            for item in pools[s]
        }
        pass2_subset = {s: pass2_by_stratum.get(s, ()) for s in short_strata}
        filtered2 = _filter_pass(pass2_subset, exclusion, locked_ids=locked_ids)
        assigned2 = _assign_unique_strata(filtered2, strata_order=tuple(short_strata))
        for s in short_strata:
            combined = pools[s] + assigned2[s]
            pools[s] = _apply_author_cap(s, combined, seed=seed)

    deficits = {s: len(pools[s]) for s in STRATA_PRIORITY if len(pools[s]) < min_pool_per_stratum}
    if deficits:
        raise ValueError(f"有効プールが下限({min_pool_per_stratum})未満の層があります: {deficits}")

    ranked_pools = {}
    selected = []
    number = 1
    for stratum in STRATA_SORTED:
        ranked = []
        for rank, item in enumerate(pools[stratum], start=1):
            entry = {
                **item,
                "stratum": stratum,
                "rank": rank,
                "rank_hash": rank_hash(stratum, item["canonical_source_id"], seed=seed),
            }
            ranked.append(entry)
        ranked_pools[stratum] = ranked
        for entry in ranked[:samples_per_stratum]:
            selected.append({**entry, "number": number})
            number += 1

    return {"pools": ranked_pools, "selected": selected}


def ui_display_order(numbers, *, seed=UI_ORDER_SEED):
    """層順先入観を防ぐため固定シードで P01..P48 の匿名表示順を返す。"""
    ordered = sorted(
        numbers,
        key=lambda n: (hashlib.sha256(f"{seed}:{n}".encode()).hexdigest(), n),
    )
    return [
        {"display_id": f"P{idx:02d}", "image_number": n}
        for idx, n in enumerate(ordered, start=1)
    ]


def generate_image_points(input_sha256, width, height, *, seed=POINT_SEED):
    """計画§3.1の5x5層化ジッター格子（25点/枚）を整数画素座標で決定論的に生成する。"""
    if width < 25 or height < 25:
        raise ValueError(f"点格子生成には25x25以上が必要です: {(width, height)}")
    points = []
    seen = set()
    for r in range(GRID_SIZE):
        y0 = (r * height) // GRID_SIZE
        y1 = ((r + 1) * height) // GRID_SIZE
        hr = y1 - y0
        my = max(1, (15 * hr) // 100)
        dy = (y1 - my) - (y0 + my)
        for c in range(GRID_SIZE):
            x0 = (c * width) // GRID_SIZE
            x1 = ((c + 1) * width) // GRID_SIZE
            wc = x1 - x0
            mx = max(1, (15 * wc) // 100)
            dx = (x1 - mx) - (x0 + mx)
            digest = hashlib.sha256(f"{seed}:{input_sha256}:{r}:{c}".encode()).digest()
            ux = int.from_bytes(digest[0:8], "big")
            uy = int.from_bytes(digest[8:16], "big")
            x = (x0 + mx) + (ux % dx)
            y = (y0 + my) + (uy % dy)
            if (x, y) in seen:
                raise RuntimeError("同一画像内で点座標が重複しました")
            seen.add((x, y))
            points.append({
                "point_index": r * GRID_SIZE + c + 1,
                "row": r,
                "col": c,
                "x": x,
                "y": y,
            })
    return points
