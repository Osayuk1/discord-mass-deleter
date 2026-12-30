"""Shared deletion engine for CLI mode and Gateway trigger mode."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

from discord_client import DiscordAPIError, DiscordClient
from filters import (
    SearchFilters,
    datetime_to_snowflake,
    is_deletable_message,
    parse_iso_timestamp,
)

SEARCH_PAGE_SIZE = 25
SEARCH_MAX_OFFSET = 9975


@dataclass
class DeletionConfig:
    """Options controlling a deletion run."""

    user_id: str
    filters: SearchFilters = field(default_factory=SearchFilters)
    delay: float = 1.1
    dry_run: bool = False
    mode: str = "auto"  # "auto", "search", or "scan"
    recent_pages: int = 2  # Top N pages checked for unindexed brand-new messages on targeted channels
    log_file: Path = Path("deleted_messages_log.jsonl")


@dataclass
class DeletionStats:
    """Counters and preview data tracked across a deletion run."""

    matched: int = 0
    deleted: int = 0
    failed: int = 0
    skipped: int = 0
    by_channel: dict[str, int] = field(default_factory=dict)
    matched_items: list[tuple[dict, str]] = field(default_factory=list)


def append_log(log_file: Path, entry: dict) -> None:
    """Append a single JSONL record to log_file."""
    try:
        with log_file.open("a", encoding="utf-8") as fh:
            json.dump(entry, fh, ensure_ascii=False)
            fh.write("\n")
    except OSError as exc:
        print(f"[Log error] {exc}")


async def _handle_match(
    client: DiscordClient,
    msg: dict,
    channel_name: str,
    config: DeletionConfig,
    stats: DeletionStats,
) -> bool:
    """Process one matched message. Returns True if deleted (or previewed)."""
    channel_id = msg["channel_id"]
    message_id = msg["id"]
    content = msg.get("content", "")
    timestamp = msg.get("timestamp", "")
    preview = content.replace("\n", " ")[:80]

    stats.matched += 1
    ch_label = f"#{channel_name}" if not channel_name.startswith("#") else channel_name
    stats.by_channel[ch_label] = stats.by_channel.get(ch_label, 0) + 1

    if config.dry_run:
        stats.matched_items.append((msg, channel_name))
        print(f"[Dry-run #{stats.matched}] {ch_label} ({timestamp[:19]}) {message_id}: {preview}")
        return True

    ok, status, reset_after = await client.delete_message(channel_id, message_id)
    if ok:
        stats.deleted += 1
        print(f"[Deleted #{stats.deleted}] {message_id} in {ch_label}: {preview}")
        append_log(
            config.log_file,
            {
                "channel_id": channel_id,
                "channel_name": channel_name,
                "message_id": message_id,
                "timestamp": timestamp,
                "content": content,
            },
        )
    elif status in (403, 404, 400):
        stats.skipped += 1
        print(f"[Skipped {status}] {message_id} in {ch_label}")
    else:
        stats.failed += 1
        print(f"[Failed {status}] {message_id} in {ch_label}")

    pause = max(config.delay, reset_after)
    if pause > 0:
        await asyncio.sleep(pause)
    return ok


async def delete_cached_matches(
    client: DiscordClient,
    items: list[tuple[dict, str]],
    config: DeletionConfig,
) -> DeletionStats:
    """Delete messages previously collected during a dry-run."""
    live_cfg = DeletionConfig(
        user_id=config.user_id,
        filters=config.filters,
        delay=config.delay,
        dry_run=False,
        mode=config.mode,
        recent_pages=0,
        log_file=config.log_file,
    )
    stats = DeletionStats()
    for msg, ch_name in items:
        await _handle_match(client, msg, ch_name, live_cfg, stats)
    return stats


async def delete_in_channel(
    client: DiscordClient,
    channel_id: str,
    channel_name: str,
    config: DeletionConfig,
    stats: DeletionStats | None = None,
    *,
    max_pages: int | None = None,
    seen_ids: set[str] | None = None,
) -> DeletionStats:
    """Scan a single channel/DM backward (optionally capped to max_pages newest pages)."""
    stats = stats or DeletionStats()
    seen_ids = seen_ids if seen_ids is not None else set()
    tr = config.filters.time_range
    before: str | None = datetime_to_snowflake(tr.end) if tr.end else None
    scope_note = f"top {max_pages} page(s)" if max_pages else tr.label
    print(f"[Scanning] #{channel_name} ({channel_id}) [{scope_note}]")

    pages = 0
    while True:
        if max_pages is not None and pages >= max_pages:
            break
        status, msgs = await client.fetch_messages(channel_id, before=before)
        pages += 1
        if status != 200:
            print(f"[Skip] #{channel_name} ({channel_id}) returned HTTP {status}")
            break
        if not msgs:
            break

        for msg in msgs:
            msg_id = msg.get("id")
            if not msg_id or msg_id in seen_ids:
                continue
            msg.setdefault("channel_id", channel_id)
            if is_deletable_message(msg, config.user_id, config.filters):
                seen_ids.add(msg_id)
                await _handle_match(client, msg, channel_name, config, stats)

        oldest_ts = parse_iso_timestamp(msgs[-1].get("timestamp"))
        if tr.start and oldest_ts and oldest_ts < tr.start:
            break
        before = msgs[-1]["id"]

    return stats


async def _build_channel_name_map(client: DiscordClient, guild_id: str) -> dict[str, str]:
    try:
        channels = await client.get_guild_channels(guild_id)
        return {ch["id"]: ch.get("name") or ch["id"] for ch in channels}
    except DiscordAPIError:
        return {}


async def _probe_unfiltered_hint(
    client: DiscordClient,
    target_kind: str,
    target_id: str,
    config: DeletionConfig,
) -> None:
    """When filtered search returns 0, check once without date/content filters to explain why."""
    f = config.filters
    has_extra_filter = (
        f.time_range.start is not None
        or f.time_range.end is not None
        or f.content_query is not None
        or f.has_type is not None
        or f.skip_pinned
    )
    if not has_extra_filter:
        return

    probe_filters = SearchFilters(
        channel_ids=f.channel_ids,
        include_nsfw=f.include_nsfw,
    )
    if target_kind == "guild":
        status, data = await client.search_guild_messages(target_id, config.user_id, probe_filters)
    else:
        status, data = await client.search_channel_messages(target_id, config.user_id, probe_filters)

    if status == 200 and isinstance(data, dict):
        total = data.get("total_results", 0)
        if total > 0:
            newest_ts = ""
            groups = data.get("messages") or []
            if groups and groups[0]:
                newest_ts = (groups[0][0].get("timestamp") or "")[:19]
            hint = f" (newest indexed: {newest_ts} UTC)" if newest_ts else ""
            print(
                f"[Hint] 0 messages matched your filter, but you have ~{total} total indexed "
                f"message(s) in this target{hint}."
            )


async def _run_search(
    client: DiscordClient,
    target_kind: str,
    target_id: str,
    channel_names: dict[str, str],
    config: DeletionConfig,
    stats: DeletionStats,
    seen_ids: set[str],
) -> bool:
    """Execute server-side filtered search for a guild or DM channel. Returns True if supported."""
    f = config.filters
    max_id_override: str | None = None
    offset = 0
    logged_total = False

    while True:
        if target_kind == "guild":
            status, data = await client.search_guild_messages(
                target_id,
                config.user_id,
                f,
                max_id_override=max_id_override,
                offset=offset,
            )
        else:
            status, data = await client.search_channel_messages(
                target_id,
                config.user_id,
                f,
                max_id_override=max_id_override,
                offset=offset,
            )

        if status in (401, 403, 404):
            return False
        if data is None:
            print(f"[Search] Unexpected status {status}; stopping search.")
            return False

        total_results = data.get("total_results", 0)
        groups = data.get("messages", [])
        if not logged_total:
            logged_total = True
            ch_info = f" across {len(f.channel_ids)} channel(s)" if f.channel_ids else ""
            print(f"[Search] Found ~{total_results} indexed message(s){ch_info} [{f.time_range.label}]")
            if total_results == 0:
                await _probe_unfiltered_hint(client, target_kind, target_id, config)

        if not groups:
            break

        oldest_id_in_page: str | None = None
        deleted_in_page = 0

        for group in groups:
            for msg in group:
                msg_id = msg.get("id")
                if not msg_id:
                    continue
                if oldest_id_in_page is None or int(msg_id) < int(oldest_id_in_page):
                    oldest_id_in_page = msg_id
                if msg_id in seen_ids:
                    continue
                if not msg.get("hit", True) and msg.get("author", {}).get("id") != config.user_id:
                    continue
                if is_deletable_message(msg, config.user_id, f):
                    seen_ids.add(msg_id)
                    ch_id = msg.get("channel_id", target_id)
                    ch_name = channel_names.get(ch_id, ch_id)
                    await _handle_match(client, msg, ch_name, config, stats)
                    if not config.dry_run:
                        deleted_in_page += 1

        if config.dry_run:
            offset += SEARCH_PAGE_SIZE
        else:
            offset += max(0, len(groups) - deleted_in_page)

        if offset > SEARCH_MAX_OFFSET:
            if oldest_id_in_page is None:
                break
            max_id_override = str(int(oldest_id_in_page) - 1)
            offset = 0
            continue

        if len(groups) < SEARCH_PAGE_SIZE and offset >= total_results:
            break

    return True


async def delete_in_guild_via_scan(
    client: DiscordClient,
    guild_id: str,
    config: DeletionConfig,
    stats: DeletionStats | None = None,
    *,
    max_pages_per_channel: int | None = None,
    seen_ids: set[str] | None = None,
) -> DeletionStats:
    """Scan selected channels (or all guild text/thread channels) backward."""
    stats = stats or DeletionStats()
    seen_ids = seen_ids if seen_ids is not None else set()
    channels = await client.get_guild_channels(guild_id)
    if config.filters.channel_ids:
        selected = set(config.filters.channel_ids)
        channels = [ch for ch in channels if ch["id"] in selected]

    print(f"[Scan] Checking {len(channels)} channel(s) in guild {guild_id}")
    for ch in channels:
        await delete_in_channel(
            client,
            ch["id"],
            ch.get("name") or ch["id"],
            config,
            stats,
            max_pages=max_pages_per_channel,
            seen_ids=seen_ids,
        )
    return stats


async def run_guild_deletion(
    client: DiscordClient,
    guild_id: str,
    config: DeletionConfig,
) -> DeletionStats:
    """Delete/preview matching messages in a guild (or selected channels inside it)."""
    stats = DeletionStats()
    seen_ids: set[str] = set()
    channel_names = await _build_channel_name_map(client, guild_id)

    if config.mode in ("auto", "search"):
        supported = await _run_search(
            client, "guild", guild_id, channel_names, config, stats, seen_ids
        )
        if supported:
            # Check newest pages of explicitly selected channels (or if recent_pages > 0) to catch
            # brand-new messages that Discord's search index hasn't indexed yet.
            if (
                config.mode == "auto"
                and config.recent_pages > 0
                and config.filters.channel_ids
            ):
                for cid in config.filters.channel_ids:
                    await delete_in_channel(
                        client,
                        cid,
                        channel_names.get(cid, cid),
                        config,
                        stats,
                        max_pages=config.recent_pages,
                        seen_ids=seen_ids,
                    )
            return stats

        if config.mode == "search":
            print("[Search] Search endpoint unavailable for this token/guild.")
            return stats
        print("[Fallback] Search unavailable — switching to channel scan...")

    return await delete_in_guild_via_scan(client, guild_id, config, stats, seen_ids=seen_ids)


async def run_channel_or_dm_deletion(
    client: DiscordClient,
    channel_id: str,
    channel_name: str,
    config: DeletionConfig,
) -> DeletionStats:
    """Delete/preview matching messages in a single DM or channel (search + recent check or scan)."""
    stats = DeletionStats()
    seen_ids: set[str] = set()

    if config.mode in ("auto", "search"):
        supported = await _run_search(
            client,
            "channel",
            channel_id,
            {channel_id: channel_name},
            config,
            stats,
            seen_ids,
        )
        if supported:
            if config.mode == "auto" and config.recent_pages > 0:
                await delete_in_channel(
                    client,
                    channel_id,
                    channel_name,
                    config,
                    stats,
                    max_pages=config.recent_pages,
                    seen_ids=seen_ids,
                )
            return stats
        if config.mode == "search":
            print("[Search] Channel search endpoint unavailable here.")
            return stats

    return await delete_in_channel(
        client, channel_id, channel_name, config, stats, seen_ids=seen_ids
    )
