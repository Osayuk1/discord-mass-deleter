"""Date, snowflake, and message filtering helpers (Python 3.12+ stdlib only)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

DISCORD_EPOCH_MS = 1420070400000

# Message types a user can actually delete (DEFAULT, REPLY, CHAT_INPUT_COMMAND, THREAD_STARTER_MESSAGE, CONTEXT_MENU_COMMAND)
DELETABLE_MESSAGE_TYPES = frozenset({0, 19, 20, 21, 23})

# Channel types that hold deletable messages directly
TEXT_CHANNEL_TYPES = frozenset({0, 5, 10, 11, 12})

VALID_HAS_TYPES = frozenset({"file", "image", "video", "link", "embed", "sound", "sticker"})


@dataclass(frozen=True)
class TimeRange:
    """UTC time bounds for filtering messages."""

    start: datetime | None = None
    end: datetime | None = None
    label: str = "all time"

    def contains(self, ts: datetime | None) -> bool:
        if ts is None:
            return False
        if self.start and ts < self.start:
            return False
        if self.end and ts > self.end:
            return False
        return True


@dataclass(frozen=True)
class SearchFilters:
    """Combined time, channel, content, and attachment filters."""

    time_range: TimeRange = field(default_factory=TimeRange)
    channel_ids: tuple[str, ...] = ()
    content_query: str | None = None
    has_type: str | None = None
    skip_pinned: bool = False
    include_nsfw: bool = True


def datetime_to_snowflake(dt: datetime) -> str:
    """Convert a timezone-aware datetime to a Discord snowflake ID string."""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    millis = int(utc_dt.timestamp() * 1000)
    snowflake = max(0, millis - DISCORD_EPOCH_MS) << 22
    return str(snowflake)


def parse_iso_timestamp(value: str | None) -> datetime | None:
    """Parse Discord ISO-8601 timestamp using Python 3.11+ stdlib."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_date_bounds(start_str: str | None, end_str: str | None) -> TimeRange:
    """Parse YYYY-MM-DD bounds, making end_str inclusive through 23:59:59.999999 UTC."""
    start_dt: datetime | None = None
    end_dt: datetime | None = None

    if start_str:
        start_dt = datetime.strptime(start_str.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if end_str:
        end_dt = datetime.strptime(end_str.strip(), "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, microsecond=999999, tzinfo=timezone.utc
        )

    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError("Start date must be on or before end date.")

    label = f"{start_str or '...'} to {end_str or 'now'} (UTC)"
    return TimeRange(start=start_dt, end=end_dt, label=label)


def parse_relative_days(spec: str) -> TimeRange:
    """Parse relative day specs like '7', '7d', '30-60', or '30d-60d' (days ago)."""
    cleaned = spec.strip().lower().replace(" ", "")
    if cleaned in {"all", "*"}:
        return TimeRange(label="all time")

    now = datetime.now(timezone.utc)
    range_match = re.fullmatch(r"(\d+)d?-(\d+)d?", cleaned)
    if range_match:
        d1, d2 = int(range_match.group(1)), int(range_match.group(2))
        older_days, newer_days = max(d1, d2), min(d1, d2)
        return TimeRange(
            start=now - timedelta(days=older_days),
            end=now - timedelta(days=newer_days) if newer_days > 0 else None,
            label=f"{newer_days}-{older_days} days ago",
        )

    single_match = re.fullmatch(r"(\d+)d?", cleaned)
    if single_match:
        days = int(single_match.group(1))
        # Leave end=None so messages sent right up to the current second are never excluded
        return TimeRange(
            start=now - timedelta(days=days),
            end=None,
            label=f"last {days} day(s)",
        )

    raise ValueError(
        f"Invalid relative range '{spec}'. Use e.g. '7d', '30-60d', or 'all'."
    )


def _matches_has_type(msg: dict, has_type: str) -> bool:
    attachments = msg.get("attachments") or []
    embeds = msg.get("embeds") or []
    content = msg.get("content") or ""
    if has_type == "file":
        return bool(attachments)
    if has_type == "image":
        return any((a.get("content_type") or "").startswith("image/") for a in attachments) or any(
            e.get("type") == "image" for e in embeds
        )
    if has_type == "video":
        return any((a.get("content_type") or "").startswith("video/") for a in attachments) or any(
            e.get("type") == "video" for e in embeds
        )
    if has_type == "sound":
        return any((a.get("content_type") or "").startswith("audio/") for a in attachments)
    if has_type == "embed":
        return bool(embeds)
    if has_type == "link":
        return "http://" in content or "https://" in content
    if has_type == "sticker":
        return bool(msg.get("sticker_items"))
    return True


def is_deletable_message(
    msg: dict,
    user_id: str,
    filters: SearchFilters | TimeRange,
) -> bool:
    """Return True if msg belongs to user_id, matches filters, and has a deletable type."""
    if msg.get("author", {}).get("id") != user_id:
        return False
    if msg.get("type", 0) not in DELETABLE_MESSAGE_TYPES:
        return False

    if isinstance(filters, TimeRange):
        sf = SearchFilters(time_range=filters)
    else:
        sf = filters

    if sf.skip_pinned and msg.get("pinned", False):
        return False

    if sf.channel_ids and msg.get("channel_id") not in sf.channel_ids:
        return False

    if sf.content_query:
        if sf.content_query.lower() not in (msg.get("content") or "").lower():
            return False

    if sf.has_type and not _matches_has_type(msg, sf.has_type):
        return False

    if sf.time_range.start is not None or sf.time_range.end is not None:
        ts = parse_iso_timestamp(msg.get("timestamp"))
        if not sf.time_range.contains(ts):
            return False

    return True
