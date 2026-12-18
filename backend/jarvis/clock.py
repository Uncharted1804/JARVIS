"""Local date and time, as given to the model (system prompt line and get_time)."""

from __future__ import annotations

import datetime as dt


def local_now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def format_now(now: dt.datetime) -> str:
    """'Friday 18 December 2026, 14:03, IST (UTC+05:30)'."""
    off = now.strftime("%z") or "+0000"
    return f"{now:%A %d %B %Y}, {now:%H:%M}, {now.tzname()} (UTC{off[:3]}:{off[3:]})"
