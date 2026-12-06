"""Round 11 - values a capture event may carry that the database or a report can't take.

BUG-R11-B4-03: the provider credit parsers did float(value) and nothing more. Python's
json module (and pydantic) accept NaN / Infinity, Numeric columns store them, SUM() of
them is NaN, and starlette's JSONResponse refuses NaN -> every report over that period
answered 500 until the row was fixed by hand. finite_float() returns None for anything
non-finite or absurd.

BUG-R11-B4-08: one NUL character (U+0000) in a prompt makes psycopg reject the whole
INSERT batch; the Cursor extension re-sends the same window every few minutes, so that
person's capture stayed stuck for days. clean_text() drops NUL.
"""
from __future__ import annotations

import math
from typing import Any, Optional

MAX_ABS_NUMBER = 1e9  # credits, cents, counts - nothing a tool reports is bigger


def finite_float(value: Any, *, max_abs: float = MAX_ABS_NUMBER) -> Optional[float]:
    """float(value), or None for None / unparsable / NaN / +-inf / beyond max_abs."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or abs(number) > max_abs:
        return None
    return number


def finite_int(value: Any) -> Optional[int]:
    """int(value), or None for None / unparsable / inf (int(float('inf')) raises)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def clean_text(value: Any) -> Optional[str]:
    """str(value) without NUL characters (Postgres text can't hold them); None stays None."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    return text.replace("\x00", "") if "\x00" in text else text
