"""保持期限ガード、同一マスク重複排除、決定論的ホールドアウト抽出、Clopper-Pearson集計。"""

import hashlib
import math
import re
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from bench.issue180.review import STRATA

from colorstats import retention

HOLD_SEED = "vlm-judge-holdout-20261212"
DEFAULT_QUOTAS = {"AUTO_PASS": 18, "HUMAN_REVIEW": 10, "AUTO_FAIL": 8}
GROUP_ORDER = ("AUTO_PASS", "HUMAN_REVIEW", "AUTO_FAIL")
FALLBACK_GROUP_ORDER = ("HUMAN_REVIEW", "AUTO_FAIL", "AUTO_PASS")
DEFAULT_STRATA = tuple(sorted(STRATA))

FORBIDDEN_REPORT_KEYS = {
    "asset_id",
    "asset_ids",
    "url",
    "source_url",
    "original_url",
    "storage_path",
    "input_path",
    "raw_path",
    "prep_path",
    "mask_path",
}
_URL_OR_PATH_RE = re.compile(
    r"(?:https?://|file://|[A-Za-z]:[/\\]|/mnt/|/home/|/Users/)", re.IGNORECASE
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_CORRECT_LABELS = {"正しい", "correct"}
_NON_CORRECT_LABELS = {"誤り", "wrong", "曖昧", "ambiguous"}


def _parse_aware_datetime(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        raise ValueError("保持期限にはタイムゾーン付きの日時が必要です")
    return dt


def assert_within_retention(deadline, *, now=None, session=None, asset_id=None):
    """保持期限内であることを確認する。超過時は即座にPermissionErrorを送出する。"""
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("現在時刻にはタイムゾーンが必要です")
    limit = _parse_aware_datetime(deadline)
    if current >= limit:
        raise PermissionError("保持期限を超過しているため画像評価を実行できません")
    if session is not None:
        if asset_id is None:
            raise PermissionError("DB台帳照合にはasset_idが必要です")
        aid = asset_id if isinstance(asset_id, UUID) else UUID(str(asset_id))
        retention.assert_usable(session, aid, images=True, now=current)


def check_manifest_retention(manifest, *, now=None, session=None):
    """manifestの保持期限を検証する。DB接続は必須とせず、session指定時のみ台帳も照合する。"""
    deadline = manifest.get("retention_until") or manifest.get("expires_at")
    if not deadline:
        raise PermissionError("manifestに保持期限が設定されていません")
    assert_within_retention(deadline, now=now)
    samples = manifest.get("samples", ())
    for sample in samples:
        sample_deadline = sample.get("retention_until") or sample.get("expires_at")
        if sample_deadline:
            assert_within_retention(sample_deadline, now=now)
    if session is not None:
        if not samples:
            raise PermissionError("DB台帳照合対象のsamplesが空です")
        for sample in samples:
            aid = sample.get("asset_id")
            if not aid:
                raise PermissionError("DB台帳照合対象のsampleにasset_idがありません")
            sample_deadline = sample.get("retention_until") or sample.get("expires_at") or deadline
            assert_within_retention(sample_deadline, now=now, session=session, asset_id=aid)


def deduplicate_units(records):
    """同一画像・同一label・同一段階群でmask_sha256が一致する領域を代表1ユニットに束ねる。"""
    stages_by_image_label = defaultdict(set)
    for rec in records:
        stages_by_image_label[(rec["image_number"], rec["label"])].add(rec["stage"])

    grouped = defaultdict(list)
    for rec in records:
        stage_group = "final_role" if rec["stage"] in {"old", "new", "final_role"} else rec["stage"]
        group_key = (
            rec["image_number"],
            rec.get("input_sha256", ""),
            stage_group,
            rec["label"],
            rec["mask_sha256"],
        )
        grouped[group_key].append(rec)

    units = []
    for (image_number, _input_sha, stage_group, label, mask_sha256), items in grouped.items():
        items_sorted = sorted(items, key=lambda r: r["key"])
        member_keys = [r["key"] for r in items_sorted]
        stages = sorted({r["stage"] for r in items_sorted})
        all_stages = stages_by_image_label[(image_number, label)]
        old_only = "old" in all_stages and "new" not in all_stages and stages == ["old"]
        units.append({
            "canonical_key": member_keys[0],
            "member_keys": member_keys,
            "image_number": image_number,
            "stratum": items_sorted[0]["stratum"],
            "stage_group": stage_group,
            "stages": stages,
            "label": label,
            "mask_sha256": mask_sha256,
            "old_only": old_only,
        })
    units.sort(key=lambda u: (u["image_number"], u["canonical_key"]))
    return units


def expand_unit_results(units, unit_decisions):
    """重複排除ユニットの判定結果を元の全領域キーへ展開する。"""
    expanded = {}
    for unit in units:
        decision = unit_decisions[unit["canonical_key"]]
        for key in unit["member_keys"]:
            expanded[key] = decision
    return expanded


def _sampling_group(decision):
    if decision == "AUTO_FAIL_CANDIDATE":
        return "AUTO_FAIL"
    if decision in DEFAULT_QUOTAS:
        return decision
    raise ValueError(f"抽出対象外の区分です: {decision}")


def _rank_key(unit, group, seed):
    digest = hashlib.sha256(f"{seed}:{unit['canonical_key']}".encode()).hexdigest()
    priority = 0 if (group == "AUTO_FAIL" and unit.get("old_only")) else 1
    return (priority, digest)


def _stratum_quotas(total, strata):
    base, rem = divmod(total, len(strata))
    return {s: base + (1 if i < rem else 0) for i, s in enumerate(strata)}


def select_holdout(units, *, seed=HOLD_SEED, quotas=None, strata=None):
    """固定seed・区分別割当・1画像上限・固定補充順で決定論的にホールドアウト標本を抽出する。"""
    target_quotas = dict(DEFAULT_QUOTAS if quotas is None else quotas)
    ordered_strata = tuple(DEFAULT_STRATA if strata is None else strata)
    total_target = sum(target_quotas.values())

    pools = {group: [] for group in GROUP_ORDER}
    for unit in units:
        group = _sampling_group(unit["decision"])
        pools[group].append(unit)
    for group in GROUP_ORDER:
        pools[group].sort(key=lambda u, g=group: _rank_key(u, g, seed))

    selected = []
    selected_keys = set()
    image_counts = defaultdict(int)
    group_counts = defaultdict(int)

    def pick(candidates, limit, max_per_image):
        picked = 0
        for unit in candidates:
            if picked >= limit:
                break
            key = unit["canonical_key"]
            img = unit["image_number"]
            if key in selected_keys or image_counts[img] >= max_per_image:
                continue
            selected.append(unit)
            selected_keys.add(key)
            image_counts[img] += 1
            group_counts[_sampling_group(unit["decision"])] += 1
            picked += 1
        return picked

    # 第1パス（1画像あたり最大1件）：区分×層の基本枠 → 同一区分内の他層補充
    for group in GROUP_ORDER:
        quota = target_quotas.get(group, 0)
        if quota <= 0:
            continue
        by_stratum = defaultdict(list)
        for unit in pools[group]:
            by_stratum[unit["stratum"]].append(unit)
        for stratum, s_quota in _stratum_quotas(quota, ordered_strata).items():
            pick(by_stratum.get(stratum, ()), s_quota, max_per_image=1)
        remaining = quota - group_counts[group]
        if remaining > 0:
            pick(pools[group], remaining, max_per_image=1)

    # 第2パス（1画像あたり最大2件）：同一区分内で第1パス未達分を補充
    for group in GROUP_ORDER:
        remaining = target_quotas.get(group, 0) - group_counts[group]
        if remaining > 0:
            pick(pools[group], remaining, max_per_image=2)

    # 区分全体の候補不足時は固定補充順（HUMAN_REVIEW -> AUTO_FAIL -> AUTO_PASS）で埋める
    for max_per_image in (1, 2):
        for group in FALLBACK_GROUP_ORDER:
            shortfall = total_target - len(selected)
            if shortfall <= 0:
                break
            pick(pools[group], shortfall, max_per_image=max_per_image)

    selected.sort(key=lambda u: (u["image_number"], u["canonical_key"]))
    blind_items = [
        {
            "canonical_key": u["canonical_key"],
            "member_keys": list(u.get("member_keys", [u["canonical_key"]])),
            "image_number": u["image_number"],
            "label": u["label"],
        }
        for u in selected
    ]
    return {
        "seed": seed,
        "selected_units": selected,
        "blind_items": blind_items,
        "group_counts": {g: group_counts[g] for g in GROUP_ORDER},
        "shortfall": max(0, total_target - len(selected)),
        "unselected_auto_pass": len(pools["AUTO_PASS"]) - group_counts["AUTO_PASS"],
        "unique_images": len(image_counts),
        "second_pass_used": any(count > 1 for count in image_counts.values()),
    }


def _binom_cdf(k, n, p):
    log_p = math.log(p)
    log_q = math.log(1.0 - p)
    lg_n1 = math.lgamma(n + 1)
    total = 0.0
    for i in range(k + 1):
        log_term = lg_n1 - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q
        total += math.exp(log_term)
    return total


def clopper_pearson_upper(k, n, *, alpha=0.05):
    """二項分布のClopper-Pearson片側信頼上限を返す。分母0ならNone。"""
    if n < 0 or k < 0 or k > n or not (0.0 < alpha < 1.0):
        raise ValueError("k, n, alphaの指定が不正です")
    if n == 0:
        return None
    if k == n:
        return 1.0
    if k == 0:
        return 1.0 - (alpha ** (1.0 / n))
    lo, hi = 0.0, 1.0
    for _ in range(64):
        mid = (lo + hi) * 0.5
        if _binom_cdf(k, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def _rate_summary(k, n):
    return {
        "k": k,
        "n": n,
        "point": (k / n) if n else None,
        "upper_95": clopper_pearson_upper(k, n, alpha=0.05),
    }


def _is_correct(human_verdict):
    if human_verdict in _CORRECT_LABELS:
        return True
    if human_verdict in _NON_CORRECT_LABELS:
        return False
    raise ValueError(f"未対応の人間判定値です: {human_verdict}")


def summarize_split(records):
    """単一データセット（校正またはホールドアウト）の誤合格指標と画像単位集計を算出する。"""
    decision_counts = {
        "AUTO_PASS": 0,
        "HUMAN_REVIEW": 0,
        "AUTO_FAIL_CANDIDATE": 0,
        "AUTO_FAIL": 0,
    }
    by_stratum = defaultdict(lambda: {"total": 0, "auto_pass": 0, "false_pass": 0})
    images = set()
    auto_pass_images = set()
    false_pass_images = set()

    n_pass = 0
    k_false_pass = 0
    n_err = 0
    n_corr = 0
    k_false_fail = 0

    for rec in records:
        decision = rec["decision"]
        if decision not in decision_counts:
            raise ValueError(f"未対応の統合区分です: {decision}")
        decision_counts[decision] += 1
        correct = _is_correct(rec["human_verdict"])
        img = rec["image_number"]
        images.add(img)
        stratum_row = by_stratum[rec["stratum"]]
        stratum_row["total"] += 1

        if correct:
            n_corr += 1
            if decision == "AUTO_FAIL":
                k_false_fail += 1
        else:
            n_err += 1

        if decision == "AUTO_PASS":
            n_pass += 1
            auto_pass_images.add(img)
            stratum_row["auto_pass"] += 1
            if not correct:
                k_false_pass += 1
                stratum_row["false_pass"] += 1
                false_pass_images.add(img)

    return {
        "total_units": len(records),
        "unique_images": len(images),
        "auto_pass_unique_images": len(auto_pass_images),
        "decision_counts": decision_counts,
        "fdr_pass": _rate_summary(k_false_pass, n_pass),
        "fpr_err": _rate_summary(k_false_pass, n_err),
        "ffr_corr": _rate_summary(k_false_fail, n_corr),
        "image_level_false_pass": _rate_summary(len(false_pass_images), len(images)),
        "by_stratum": {k: dict(v) for k, v in sorted(by_stratum.items())},
    }


def _check_text(value):
    if _URL_OR_PATH_RE.search(value) or _UUID_RE.search(value):
        raise ValueError(f"レポートにURL・パス・UUIDが含まれています: {value}")


def assert_no_identifiers(report):
    """出力レポートにアセットID・URL・原画像パスが混入していないことを検証する。"""
    def _walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in FORBIDDEN_REPORT_KEYS:
                    raise ValueError(f"レポートに禁止識別子キーが含まれています: {key}")
                if isinstance(key, (UUID, Path)):
                    raise ValueError(f"レポートのキーに禁止識別子型が含まれています: {key}")
                if isinstance(key, str):
                    _check_text(key)
                _walk(value)
        elif isinstance(node, (list, tuple, set)):
            for item in node:
                _walk(item)
        elif isinstance(node, (UUID, Path)):
            raise ValueError(f"レポートに禁止識別子型が含まれています: {node}")
        elif isinstance(node, str):
            _check_text(node)

    _walk(report)
    return report


def summarize_evaluation(calibration_records, holdout_records):
    """校正セットとホールドアウトを分離して集計し、画像重複と識別子非混入を検証して返す。"""
    overlap = {r["image_number"] for r in calibration_records} & {
        r["image_number"] for r in holdout_records
    }
    if overlap:
        raise ValueError(f"校正セットとホールドアウトで画像番号が重複しています: {sorted(overlap)}")
    report = {
        "calibration": summarize_split(calibration_records),
        "holdout": summarize_split(holdout_records),
    }
    return assert_no_identifiers(report)
