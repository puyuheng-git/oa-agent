from __future__ import annotations

from datetime import datetime

_Q_MAX = 100


def normalize_document_q(q: str | None) -> str | None:
    if q is None:
        return None
    s = q.strip()
    if not s:
        return None
    return s[:_Q_MAX]


def parse_document_created_from(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except ValueError:
        return None
