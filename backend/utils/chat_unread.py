"""Round 9 (PERF-ALL-01): the unread-count window.

The group and DM unread-count endpoints anti-joined the user's ENTIRE message
history against read receipts on every call (every tab, every 2-3 minutes and on
each reconnect), so the cost grew with every message ever sent. Messages older than
CHAT_UNREAD_WINDOW_DAYS (default 90) no longer count as "unread" for the badges -
the scan is bounded by date (created_at is indexed) instead of by history size.
"""
import os
from datetime import datetime, timedelta


def unread_window_start() -> datetime:
    try:
        days = max(1, int(os.getenv("CHAT_UNREAD_WINDOW_DAYS") or 90))
    except ValueError:
        days = 90
    return datetime.utcnow() - timedelta(days=days)
