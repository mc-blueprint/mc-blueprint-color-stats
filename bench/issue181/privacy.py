"""Issue #181 共通の識別子・OSユーザー名・ローカルパス非漏洩チェッカー。"""

import os
import re

from bench.issue182.sampling import assert_no_identifiers

FORBIDDEN_EXTRA_KEYS = frozenset({
    "canonical_source_id",
    "native_id",
    "hostname",
    "username",
})

_EXTRA_FORBIDDEN_RE = re.compile(
    r"(?:wikimedia_commons:pageid:|/(?:tmp|var|data)/|\\\\[^\\\s]+\\[^\\\s]+)",
    re.IGNORECASE,
)


def _collect_forbidden_users(extra_forbidden_users=()):
    raw = [
        os.environ.get("USERNAME", ""),
        os.environ.get("USER", ""),
        os.environ.get("LOGNAME", ""),
        *os.environ.get("ISSUE181_FORBIDDEN_USERS", "").split(","),
        *(extra_forbidden_users or ()),
    ]
    return {item.strip().lower() for item in raw if item and len(item.strip()) >= 3}


def assert_no_leakage(obj, *, extra_forbidden_users=()):
    """全公式集計成果物およびHTMLに対し識別子・パス・OSユーザー名非混入を強制する。

    禁止ユーザー名は環境変数（USERNAME/USER/LOGNAME/ISSUE181_FORBIDDEN_USERS）または
    extra_forbidden_users から供給し、非単語境界も含む部分一致で検出する。
    """
    assert_no_identifiers(obj)
    forbidden_users = _collect_forbidden_users(extra_forbidden_users)

    def _check_str(value: str) -> None:
        if _EXTRA_FORBIDDEN_RE.search(value):
            raise ValueError(f"禁止された識別子またはパスが含まれています: {value[:80]}")
        lowered = value.lower()
        for user in forbidden_users:
            if user in lowered:
                raise ValueError("出力にOSユーザー名が混入しています")

    def _walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).lower() in FORBIDDEN_EXTRA_KEYS:
                    raise ValueError(f"出力に禁止識別子キーが含まれています: {key}")
                if isinstance(key, str):
                    _check_str(key)
                _walk(value)
        elif isinstance(node, (list, tuple, set)):
            for item in node:
                _walk(item)
        elif isinstance(node, str):
            _check_str(node)

    _walk(obj)
    return obj
