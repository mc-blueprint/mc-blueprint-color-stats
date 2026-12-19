"""Issue #181 決定論的標本抽選（clshow=!hidden照会・除外・適格・繰上げ）と5x5点格子生成。"""

import hashlib
import html
import re
from collections import defaultdict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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

from colorstats.collect.commons import ENDPOINT, _text

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_CANONICAL_ID_RE = re.compile(r"^wikimedia_commons:pageid:([1-9][0-9]*)$")
_UNKNOWN_ARTISTS = {"", "unknown", "unknown author", "anonymous", "unidentified"}
_PD_ONLY_ARTISTS = {"pd", "public domain"}
_ALLOWED_MIME = frozenset({"image/jpeg", "image/png"})
MAX_FILE_BYTES = 25_000_000
MIN_SHORT_EDGE = 640

ALLOWED_LICENSES = frozenset({
    "cc0",
    "pd",
    "cc-by-1.0",
    "cc-by-2.0",
    "cc-by-2.5",
    "cc-by-3.0",
    "cc-by-4.0",
    "cc-by-sa-1.0",
    "cc-by-sa-2.0",
    "cc-by-sa-2.5",
    "cc-by-sa-3.0",
    "cc-by-sa-4.0",
})


def _compile_exclude_pattern(words):
    escaped = "|".join(re.escape(w) for w in words)
    return re.compile(rf"\b(?:{escaped})\b", re.IGNORECASE)


_EXCLUDE_PATTERNS = {
    stratum: _compile_exclude_pattern(words)
    for stratum, words in STRATUM_EXCLUDE_WORDS.items()
}


def is_excluded_by_keywords(stratum, title, categories=()):
    """タイトル＋非隠しカテゴリに対し_→空白・連続空白正規化後の英単語境界一致で除外判定する。"""
    pattern = _EXCLUDE_PATTERNS[stratum]
    parts = [title or "", *(categories or ())]
    normalized = _WHITESPACE_RE.sub(
        " ", " ".join(p.replace("_", " ") for p in parts if p)
    ).strip()
    return bool(pattern.search(normalized))


def normalize_artist(artist):
    """HTMLエンティティ復号・タグ除去・連続空白正規化・小文字化した作者名を返す。"""
    unescaped = html.unescape(artist or "")
    text = _HTML_TAG_RE.sub(" ", unescaped)
    return _WHITESPACE_RE.sub(" ", text).strip().lower()


def _normalize_license(value: str | None) -> str:
    text = (value or "").strip().lower().replace("_", "-")
    if text.startswith("pd-") or text == "public domain":
        return "pd"
    if text.startswith("cc0"):
        return "cc0"
    return text


def author_key(candidate):
    """撮影者上限用の決定論的キー。作者不明・PDのみの場合は候補固有キーを返す。"""
    normalized = normalize_artist(candidate.get("artist"))
    cid = candidate["canonical_source_id"]
    lic = _normalize_license(candidate.get("license"))
    if (
        normalized in _UNKNOWN_ARTISTS
        or candidate.get("is_pd_without_named_author")
        or (lic == "pd" and normalized in _PD_ONLY_ARTISTS)
    ):
        return f"__unknown__:{cid}"
    return f"author:{normalized}"


def normalize_url(url: str | None) -> str:
    """スキーム/ホスト小文字化・フラグメント除去・utm_*クエリ除去した正規化URLを返す。"""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    kept_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    return urlunsplit((
        parts.scheme.lower(),
        parts.netloc.lower(),
        parts.path,
        urlencode(kept_query),
        "",
    ))


def extract_pageid(value: str | None) -> str | None:
    """canonical_source_idまたは数値文字列からWikimedia Commonsのpageid文字列を取り出す。"""
    if not value:
        return None
    text = str(value).strip()
    match = _CANONICAL_ID_RE.fullmatch(text)
    if match:
        return match.group(1)
    if text.isdigit() and int(text) > 0:
        return str(int(text))
    return None


def normalize_exclusion_set(exclusion: dict | None) -> dict:
    """除外集合の4キーを正規化し、canonical_source_idとnative_id(pageid)を相互展開する。"""
    exclusion = exclusion or {}
    cids = set()
    nids = set()
    for cid in exclusion.get("canonical_source_ids", ()):
        if cid:
            cids.add(str(cid).strip())
            pid = extract_pageid(cid)
            if pid:
                nids.add(pid)
                cids.add(f"wikimedia_commons:pageid:{pid}")
    for nid in exclusion.get("native_ids", ()):
        if nid:
            s = str(nid).strip()
            nids.add(s)
            pid = extract_pageid(s)
            if pid:
                nids.add(pid)
                cids.add(f"wikimedia_commons:pageid:{pid}")
    return {
        "canonical_source_ids": cids,
        "native_ids": nids,
        "source_urls": {normalize_url(u) for u in exclusion.get("source_urls", ()) if u},
        "image_urls": {normalize_url(u) for u in exclusion.get("image_urls", ()) if u},
        "sha1s": {str(s).strip().lower() for s in exclusion.get("sha1s", ()) if s},
    }


def is_excluded_candidate(candidate, exclusion):
    """抽選前4キー（canonical_source_id/native_id, 正規化URL2種, 小文字SHA-1）で除外判定。"""
    norm = normalize_exclusion_set(exclusion)
    cid = candidate.get("canonical_source_id")
    if cid and (cid in norm["canonical_source_ids"]):
        return True
    pid = extract_pageid(cid) or extract_pageid(candidate.get("native_id"))
    if pid and (
        pid in norm["native_ids"]
        or f"wikimedia_commons:pageid:{pid}" in norm["canonical_source_ids"]
    ):
        return True
    nid = candidate.get("native_id")
    if nid and str(nid).strip() in norm["native_ids"]:
        return True
    src_url = normalize_url(candidate.get("source_url"))
    if src_url and src_url in norm["source_urls"]:
        return True
    img_url = normalize_url(candidate.get("image_url"))
    if img_url and img_url in norm["image_urls"]:
        return True
    sha1 = (candidate.get("sha1") or "").strip().lower()
    if sha1 and sha1 in norm["sha1s"]:
        return True
    return False


def is_eligible_metadata(candidate) -> bool:
    """計画§2.2のメタデータ適格条件（正規ID・権利帰属完備・形式/寸法/容量）を判定する。"""
    cid = candidate.get("canonical_source_id") or ""
    if not _CANONICAL_ID_RE.fullmatch(cid):
        return False
    lic = _normalize_license(candidate.get("license"))
    if lic not in ALLOWED_LICENSES:
        return False
    has_author_or_pd = bool(
        (candidate.get("artist") or "").strip()
        or (candidate.get("attribution") or "").strip()
        or lic == "pd"
    )
    if (
        not has_author_or_pd
        or not (candidate.get("source_url") or "").strip()
        or not (candidate.get("license_url") or "").strip()
    ):
        return False
    if (candidate.get("mime") or "").strip().lower() not in _ALLOWED_MIME:
        return False
    img_url = (candidate.get("image_url") or "").strip()
    if not img_url or "/archive/" in img_url.lower():
        return False
    width = int(candidate.get("width") or 0)
    height = int(candidate.get("height") or 0)
    size_bytes = int(candidate.get("size_bytes") or 0)
    if min(width, height) < MIN_SHORT_EDGE:
        return False
    if size_bytes <= 0 or size_bytes > MAX_FILE_BYTES:
        return False
    return True


def query_commons_stratum(client, query: str, *, limit: int = 48, offset: int = 0, language="en"):
    """計画§2.1どおりのクエリとclshow=!hiddenでCommons Action APIから候補メタデータを照会する。

    clientはCommonsAdapter互換のpolicyと_get(url)を持つこと。
    """
    maxlag = client.policy["maxlag"]
    search_params = {
        "action": "query",
        "format": "json",
        "formatversion": 2,
        "maxlag": maxlag,
        "list": "search",
        "srnamespace": 6,
        "srsearch": query,
        "srlimit": limit,
        "sroffset": offset,
        "srsort": "relevance",
        "srwhat": "text",
        "srqiprofile": "classic",
        "uselang": language,
    }
    search_resp = client._get(ENDPOINT + "?" + urlencode(search_params))
    hits = search_resp.get("query", {}).get("search", [])
    results = []
    for hit in hits:
        pageid = int(hit["pageid"])
        meta_params = {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "maxlag": maxlag,
            "pageids": pageid,
            "prop": "imageinfo|categories",
            "cllimit": "max",
            "clshow": "!hidden",
            "iiprop": "url|size|mime|sha1|timestamp|extmetadata",
            "iiextmetadatalanguage": language,
        }
        resp = client._get(ENDPOINT + "?" + urlencode(meta_params))
        pages = resp.get("query", {}).get("pages", [])
        if not pages or not pages[0].get("imageinfo"):
            continue
        info = pages[0]["imageinfo"][0]
        categories = [c.get("title", "") for c in pages[0].get("categories", [])]
        while "clcontinue" in resp.get("continue", {}):
            cont_params = {
                "action": "query",
                "format": "json",
                "formatversion": 2,
                "maxlag": maxlag,
                "pageids": pageid,
                "prop": "categories",
                "cllimit": "max",
                "clshow": "!hidden",
                "clcontinue": resp["continue"]["clcontinue"],
                "continue": resp["continue"]["continue"],
            }
            resp = client._get(ENDPOINT + "?" + urlencode(cont_params))
            for page in resp.get("query", {}).get("pages", []):
                categories.extend(c.get("title", "") for c in page.get("categories", []))

        ext = info.get("extmetadata", {})

        def _val(key, ext=ext):
            return _text(ext.get(key, {}).get("value", "")) or ""

        raw_license = _val("License") or _val("LicenseShortName")
        results.append({
            "canonical_source_id": f"wikimedia_commons:pageid:{pageid}",
            "native_id": str(pageid),
            "title": pages[0].get("title") or hit.get("title", ""),
            "categories": categories,
            "artist": _val("Artist"),
            "attribution": _val("Attribution"),
            "license": raw_license,
            "license_url": _val("LicenseUrl"),
            "source_url": info.get("descriptionurl", ""),
            "image_url": info.get("url", ""),
            "mime": info.get("mime", ""),
            "width": int(info.get("width") or 0),
            "height": int(info.get("height") or 0),
            "size_bytes": int(info.get("size") or 0),
            "sha1": (info.get("sha1") or "").lower(),
        })
    return results


def rank_hash(stratum, canonical_source_id, *, seed=SAMPLE_SEED):
    """決定論的層内順位ハッシュ SHA-256(f"{seed}:{stratum}:{canonical_source_id}")。"""
    return hashlib.sha256(f"{seed}:{stratum}:{canonical_source_id}".encode()).hexdigest()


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


def _filter_pass(candidates_by_stratum, exclusion, *, locked_ids=(), enforce_eligibility=True):
    """除外集合・§2.2適格条件・単語境界除外を通過した候補を (stratum -> {cid: item}) で返す。"""
    locked = set(locked_ids)
    norm_exclusion = normalize_exclusion_set(exclusion)
    filtered = {s: {} for s in STRATA_PRIORITY}
    for stratum, items in candidates_by_stratum.items():
        if stratum not in filtered:
            raise ValueError(f"未知の層です: {stratum}")
        for item in items:
            cid = item["canonical_source_id"]
            if cid in locked or is_excluded_candidate(item, norm_exclusion):
                continue
            if enforce_eligibility and not is_eligible_metadata(item):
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
    enforce_eligibility=True,
):
    """計画§2.1の非侵食2段クエリ帰属・§2.2適格・作者上限・決定論的順位付けを実行する。"""
    norm_exclusion = normalize_exclusion_set(exclusion)
    filtered1 = _filter_pass(
        pass1_by_stratum, norm_exclusion, enforce_eligibility=enforce_eligibility
    )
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
        filtered2 = _filter_pass(
            pass2_subset,
            norm_exclusion,
            locked_ids=locked_ids,
            enforce_eligibility=enforce_eligibility,
        )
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


def resolve_replacements(
    ranked_pools: dict,
    fetcher,
    *,
    existing_raw_sha256=(),
    existing_input_sha256=(),
    samples_per_stratum: int = SAMPLES_PER_STRATUM,
) -> dict:
    """計画§2.4.3のStep 4取得・prep失敗およびSHA重複時の機械繰上げとログ記録を実行する。

    fetcher(candidate) は成功時に {"raw_sha256", "input_sha256", "width", "height",
    "exif_orientation"} を含む辞書を返し、取得・復号・権利再検証失敗時は例外を送出する。
    """
    seen_raw = {s.lower() for s in existing_raw_sha256}
    seen_input = {s.lower() for s in existing_input_sha256}
    final_selected = []
    replacement_log = []
    number = 1

    for stratum in STRATA_SORTED:
        pool = sorted(ranked_pools[stratum], key=lambda r: int(r["rank"]))
        accepted = []
        for candidate in pool:
            if len(accepted) >= samples_per_stratum:
                break
            reason = None
            fetched = None
            try:
                fetched = fetcher(candidate)
            except Exception as error:
                reason = f"fetch_or_prep_error:{type(error).__name__}"
            if reason is None:
                raw_sha = (fetched.get("raw_sha256") or "").lower()
                inp_sha = (fetched.get("input_sha256") or "").lower()
                w = int(fetched.get("width") or 0)
                h = int(fetched.get("height") or 0)
                orient = int(fetched.get("exif_orientation", 1))
                if w < 25 or h < 25:
                    reason = "extreme_aspect_ratio"
                elif orient != 1:
                    reason = "invalid_exif_orientation"
                elif not raw_sha or raw_sha in seen_raw:
                    reason = "duplicate_raw_sha256"
                elif not inp_sha or inp_sha in seen_input:
                    reason = "duplicate_input_sha256"
            if reason is not None:
                replacement_log.append({
                    "stratum": stratum,
                    "dropped_rank": int(candidate["rank"]),
                    "dropped_canonical_source_id": candidate["canonical_source_id"],
                    "reason": reason,
                })
                continue
            seen_raw.add(raw_sha)
            seen_input.add(inp_sha)
            accepted.append({**candidate, **fetched, "number": number})
            number += 1
        if len(accepted) < samples_per_stratum:
            raise ValueError(
                f"層 {stratum} の有効標本が不足しています "
                f"({len(accepted)}/{samples_per_stratum})"
            )
        final_selected.extend(accepted)

    return {"selected": final_selected, "replacement_log": replacement_log}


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
