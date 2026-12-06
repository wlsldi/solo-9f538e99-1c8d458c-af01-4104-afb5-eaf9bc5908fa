"""Small formatting helpers exposed to Jinja templates."""

from __future__ import annotations

from datetime import UTC, datetime

from flask import Flask

from .store import LAST_ACTION_LABELS, utc_iso


def _fmt_utc(ts) -> str:
    if not ts:
        return "—"
    try:
        return utc_iso(int(ts))
    except (TypeError, ValueError):
        return "—"


def _fmt_age(ts) -> str:
    if not ts:
        return "—"
    delta = int(datetime.now(UTC).timestamp()) - int(ts)
    if delta < 0:
        return "刚刚"
    if delta < 60:
        return f"{delta} 秒前"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def _fmt_ttl(ttl) -> str:
    try:
        ttl = int(ttl)
    except (TypeError, ValueError):
        return "—"
    if ttl == -2:
        return "不存在"
    if ttl == -1:
        return "无到期时间"
    if ttl < 60:
        return f"{ttl} 秒"
    if ttl < 3600:
        return f"{ttl // 60} 分 {ttl % 60} 秒"
    if ttl < 86400:
        return f"{ttl // 3600} 时 {(ttl % 3600) // 60} 分"
    return f"{ttl // 86400} 天 {(ttl % 86400) // 3600} 时"


def _fmt_utf8_bytes(value) -> int:
    """UTF-8 byte length of a path string (the quota accounting unit)."""
    if value is None:
        return 0
    if isinstance(value, bytes):
        return len(value)
    return len(str(value).encode("utf-8"))


def _fmt_bytes(value) -> str:
    """Human-readable byte count for quota displays."""
    try:
        size = int(value)
    except (TypeError, ValueError):
        return "—"
    if size < 1024:
        return f"{size} B"
    units = ("KiB", "MiB", "GiB", "TiB")
    number = float(size)
    for unit in units:
        number /= 1024.0
        if number < 1024 or unit == units[-1]:
            return f"{number:.1f} {unit}"


def register_template_helpers(app: Flask) -> None:
    app.jinja_env.filters["utc"] = _fmt_utc
    app.jinja_env.filters["age"] = _fmt_age
    app.jinja_env.filters["ttl"] = _fmt_ttl
    app.jinja_env.filters["utf8_bytes"] = _fmt_utf8_bytes
    app.jinja_env.filters["bytes_human"] = _fmt_bytes
    app.jinja_env.globals["last_action_label"] = lambda value: LAST_ACTION_LABELS.get(
        value, value or "—"
    )
