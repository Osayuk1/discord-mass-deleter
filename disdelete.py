#!/usr/bin/env python3
"""Modern Discord userbot mass message deleter (CLI + in-Discord trigger watcher)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

from deleter import (
    DeletionConfig,
    DeletionStats,
    delete_cached_matches,
    delete_in_guild_via_scan,
    run_channel_or_dm_deletion,
    run_guild_deletion,
)
from discord_client import DiscordAPIError, DiscordClient
from filters import (
    VALID_HAS_TYPES,
    SearchFilters,
    TimeRange,
    parse_date_bounds,
    parse_relative_days,
)
from trigger import GatewayTriggerWatcher


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Delete your own Discord messages in any server or DM via CLI or in-chat trigger."
    )
    parser.add_argument("--token", help="Discord user token (or set DISCORD_TOKEN env var).")
    parser.add_argument("--guild", help="Target Guild (server) ID.")
    parser.add_argument("--channel", help="Target single Channel/Thread/DM ID.")
    parser.add_argument(
        "--channels",
        help="Comma-separated Channel/Thread IDs inside --guild to filter server-side.",
    )
    parser.add_argument("--days", help="Relative days range (e.g. '7d', '30-60d', 'all').")
    parser.add_argument("--start", help="Start date YYYY-MM-DD (UTC).")
    parser.add_argument("--end", help="End date YYYY-MM-DD (UTC, inclusive).")
    parser.add_argument("--all", action="store_true", help="Match messages from all time.")
    parser.add_argument("--contains", help="Only match messages containing this text.")
    parser.add_argument(
        "--has",
        choices=sorted(VALID_HAS_TYPES),
        help="Filter by attachment/content type (file, image, video, link, embed, sound, sticker).",
    )
    parser.add_argument("--skip-pinned", action="store_true", help="Skip pinned messages.")
    parser.add_argument("--no-nsfw", action="store_true", help="Exclude NSFW channels in search.")
    parser.add_argument(
        "--mode",
        choices=["auto", "search", "scan"],
        default="auto",
        help="Lookup mode: auto (search + recent check), search (index only), or scan (live history).",
    )
    parser.add_argument(
        "--recent-pages",
        type=int,
        default=2,
        help="Top N live pages to check on selected channels/DMs for unindexed messages (default: 2).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.1,
        help="Delay in seconds between deletions to reduce rate-limit flags (default: 1.1).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview matching messages without deleting anything.",
    )
    parser.add_argument(
        "--log-file",
        default="deleted_messages_log.jsonl",
        help="Path to append JSONL deletion logs (default: deleted_messages_log.jsonl).",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run as an in-Discord trigger watcher (e.g. type 'hmmm 7d' in chat).",
    )
    parser.add_argument(
        "--trigger",
        default="hmmm",
        help="Trigger word for --watch mode (default: hmmm).",
    )
    return parser


def resolve_token(cli_token: str | None) -> str:
    token = (cli_token or os.environ.get("DISCORD_TOKEN") or "").strip()
    if not token:
        token = getpass.getpass("Discord Token (hidden input): ").strip()
    if not token:
        raise SystemExit("Error: No token provided.")
    return token


def resolve_time_range(args: argparse.Namespace) -> TimeRange:
    if args.all:
        return TimeRange(label="all time")
    if args.days:
        return parse_relative_days(args.days)
    if args.start or args.end:
        return parse_date_bounds(args.start, args.end)

    print("\nSelect time range:")
    print("  1) Relative days (e.g. 7d, 30-60d)")
    print("  2) Calendar dates (YYYY-MM-DD)")
    print("  3) All time")
    choice = input("Choice [1/2/3]: ").strip()
    if choice == "1":
        spec = input("Enter days (e.g. 7d or 30-60d): ").strip()
        return parse_relative_days(spec)
    if choice == "2":
        start_s = input("Start date YYYY-MM-DD (blank for beginning): ").strip() or None
        end_s = input("End date YYYY-MM-DD (blank for now): ").strip() or None
        return parse_date_bounds(start_s, end_s)
    if choice == "3":
        return TimeRange(label="all time")
    raise ValueError("Invalid time range choice.")


def _channel_type_label(ch_type: int) -> str:
    return {
        0: "text",
        5: "news",
        10: "news-thread",
        11: "thread",
        12: "priv-thread",
    }.get(ch_type, f"type-{ch_type}")


def _dm_label(dm: dict) -> str:
    dm_type = dm.get("type", 1)
    if dm_type == 3:
        name = dm.get("name")
        if name:
            return f"Group: {name}"
        recips = [r.get("username", "?") for r in dm.get("recipients") or []]
        return f"Group: {', '.join(recips[:4])}"
    recips = dm.get("recipients") or []
    if recips:
        u = recips[0]
        return f"@{u.get('username', 'unknown')} ({u.get('id', '')})"
    return f"DM {dm.get('id', '')}"


async def pick_guild_channels_interactive(
    client: DiscordClient, guild_id: str, guild_name: str
) -> tuple[str, ...]:
    """Let user pick all channels or specific channel(s) inside a server."""
    print(f"\nFetching channels in '{guild_name}'...")
    channels = await client.get_guild_channels(guild_id)
    if not channels:
        print("No readable text channels returned; using server-wide search.")
        return ()

    print(f"\nChannels in '{guild_name}' ({len(channels)}):")
    for idx, ch in enumerate(channels, start=1):
        kind = _channel_type_label(ch.get("type", 0))
        nsfw_tag = " [NSFW]" if ch.get("nsfw") else ""
        print(f"  {idx:>3}) #{ch.get('name', ch['id'])} [{kind}{nsfw_tag}] ({ch['id']})")
    print("    a) All channels in server")

    raw = input("\nSelect channel # (e.g. 1 or 1,4,7) or [a] for all [a]: ").strip().lower()
    if not raw or raw in ("a", "all"):
        return ()

    selected_ids: list[str] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        idx = int(part) - 1
        if not (0 <= idx < len(channels)):
            raise ValueError(f"Channel selection '{part}' out of range.")
        cid = channels[idx]["id"]
        if cid not in selected_ids:
            selected_ids.append(cid)
    return tuple(selected_ids)


async def pick_dm_interactive(client: DiscordClient) -> tuple[str, str, str]:
    """List open DMs and Group DMs for selection."""
    print("\nFetching your DMs...")
    dms = await client.get_dm_channels()
    if not dms:
        raise ValueError("No open DM channels found.")

    dms.sort(key=lambda d: int(d.get("last_message_id") or 0), reverse=True)
    print("\nYour DMs / Group DMs:")
    for idx, dm in enumerate(dms[:40], start=1):
        print(f"  {idx:>3}) {_dm_label(dm)} ({dm['id']})")

    choice = input("\nSelect DM #: ").strip()
    idx = int(choice) - 1
    if not (0 <= idx < min(len(dms), 40)):
        raise ValueError("DM selection out of range.")
    picked = dms[idx]
    return "channel", picked["id"], _dm_label(picked)


async def pick_target_interactive(client: DiscordClient) -> tuple[str, str, str, tuple[str, ...]]:
    """Return (target_type, target_id, display_name, channel_ids_filter)."""
    print("\nFetching your servers...")
    guilds = await client.get_guilds()
    guilds.sort(key=lambda g: g.get("name", "").lower())

    print("\nYour servers:")
    for idx, g in enumerate(guilds, start=1):
        print(f"  {idx:>3}) {g.get('name', 'Unknown')} ({g['id']})")
    print("    d) Pick from your DMs / Group DMs")
    print("    c) Enter a specific Channel / DM ID")
    print("    g) Enter a Guild ID manually")

    choice = input("\nSelect server # or [d/c/g]: ").strip().lower()
    if choice == "d":
        t_type, t_id, t_name = await pick_dm_interactive(client)
        return t_type, t_id, t_name, ()
    if choice == "c":
        cid = input("Channel / DM ID: ").strip()
        ch = await client.get_channel(cid)
        return "channel", cid, (ch or {}).get("name") or cid, ()
    if choice == "g":
        gid = input("Guild ID: ").strip()
        ch_ids = await pick_guild_channels_interactive(client, gid, gid)
        return "guild", gid, gid, ch_ids

    idx = int(choice) - 1
    if not (0 <= idx < len(guilds)):
        raise ValueError("Selection out of range.")
    picked = guilds[idx]
    ch_ids = await pick_guild_channels_interactive(
        client, picked["id"], picked.get("name", picked["id"])
    )
    return "guild", picked["id"], picked.get("name", picked["id"]), ch_ids


def resolve_extra_filters(
    args: argparse.Namespace,
    time_range: TimeRange,
    channel_ids: tuple[str, ...],
    interactive: bool,
) -> SearchFilters:
    content_q = args.contains
    has_t = args.has
    skip_pinned = args.skip_pinned

    if interactive and not (content_q or has_t or skip_pinned):
        add_filters = input("Add keyword / attachment / pinned filters? [y/N]: ").strip().lower()
        if add_filters in ("y", "yes"):
            kw = input("Keyword contains (blank for any): ").strip()
            content_q = kw or None
            has_in = input(
                "Type filter [file/image/video/link/embed] (blank for any): "
            ).strip().lower()
            if has_in:
                if has_in not in VALID_HAS_TYPES:
                    raise ValueError(f"Unsupported --has type '{has_in}'.")
                has_t = has_in
            pin_in = input("Skip pinned messages? [y/N]: ").strip().lower()
            skip_pinned = pin_in in ("y", "yes")

    return SearchFilters(
        time_range=time_range,
        channel_ids=channel_ids,
        content_query=content_q,
        has_type=has_t,
        skip_pinned=skip_pinned,
        include_nsfw=not args.no_nsfw,
    )


def _print_summary(stats: DeletionStats, dry_run: bool) -> None:
    if stats.by_channel:
        breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(stats.by_channel.items()))
        print(f"\nChannel breakdown: {breakdown}")
    label = "Dry-run complete" if dry_run else "Finished"
    print(
        f"{label}! matched={stats.matched} deleted={stats.deleted} "
        f"skipped={stats.skipped} failed={stats.failed}"
    )


async def run_single_cli_job(
    client: DiscordClient,
    user_id: str,
    username: str,
    args: argparse.Namespace,
    interactive: bool,
) -> None:
    if args.channel:
        target_type, target_id = "channel", args.channel.strip()
        ch = await client.get_channel(target_id)
        target_name = (ch or {}).get("name") or target_id
        channel_ids: tuple[str, ...] = ()
    elif args.guild:
        target_type, target_id = "guild", args.guild.strip()
        target_name = target_id
        channel_ids = (
            tuple(c.strip() for c in args.channels.split(",") if c.strip())
            if args.channels
            else ()
        )
    else:
        target_type, target_id, target_name, channel_ids = await pick_target_interactive(client)

    time_range = resolve_time_range(args)
    filters = resolve_extra_filters(args, time_range, channel_ids, interactive)

    mode = args.mode
    if interactive and mode == "auto" and target_type == "guild" and not channel_ids:
        m_choice = input("Lookup mode [1=Auto(Search), 2=Live Scan All Channels] [1]: ").strip()
        if m_choice == "2":
            mode = "scan"

    dry_run = args.dry_run
    if interactive and not args.dry_run:
        ans = input("Dry-run first (preview without deleting)? [Y/n]: ").strip().lower()
        dry_run = ans not in ("n", "no")

    filter_parts = []
    if filters.channel_ids:
        filter_parts.append(f"{len(filters.channel_ids)} channel(s)")
    if filters.content_query:
        filter_parts.append(f"contains='{filters.content_query}'")
    if filters.has_type:
        filter_parts.append(f"has={filters.has_type}")
    if filters.skip_pinned:
        filter_parts.append("skip_pinned")
    filter_summary = ", ".join(filter_parts) if filter_parts else "none"

    print(
        f"\nTarget : {target_type} '{target_name}' ({target_id})\n"
        f"Author : {username} ({user_id})\n"
        f"Range  : {filters.time_range.label}\n"
        f"Filters: {filter_summary}\n"
        f"Mode   : {mode} | Delay: {args.delay}s | Dry-run: {dry_run}"
    )

    if not dry_run and interactive:
        confirm = input("Proceed with deletion? [y/N]: ").strip().lower()
        if confirm not in ("y", "yes"):
            print("Cancelled.")
            return

    config = DeletionConfig(
        user_id=user_id,
        filters=filters,
        delay=max(0.0, args.delay),
        dry_run=dry_run,
        mode=mode,
        recent_pages=max(0, args.recent_pages),
        log_file=Path(args.log_file),
    )

    if target_type == "channel":
        stats = await run_channel_or_dm_deletion(client, target_id, target_name, config)
    else:
        stats = await run_guild_deletion(client, target_id, config)
        # If server-wide search returned 0, offer a 1-page live scan across channels for brand-new msgs
        if (
            interactive
            and stats.matched == 0
            and mode == "auto"
            and not filters.channel_ids
        ):
            check_live = input(
                "Search returned 0. Check newest 1 page across channels for unindexed messages? [y/N]: "
            ).strip().lower()
            if check_live in ("y", "yes"):
                stats = await delete_in_guild_via_scan(
                    client, target_id, config, stats, max_pages_per_channel=1
                )

    _print_summary(stats, dry_run)

    if dry_run and interactive and stats.matched > 0:
        now_del = input(
            f"\nDelete these {stats.matched} matched message(s) now? [y/N]: "
        ).strip().lower()
        if now_del in ("y", "yes"):
            del_stats = await delete_cached_matches(client, stats.matched_items, config)
            _print_summary(del_stats, dry_run=False)


async def run_cli_delete(args: argparse.Namespace, token: str) -> None:
    interactive = not (args.guild or args.channel)
    async with DiscordClient(token) as client:
        me = await client.get_me()
        user_id = me["id"]
        username = me.get("username", user_id)
        print(f"\nAuthenticated as: {username} ({user_id})")

        while True:
            await run_single_cli_job(client, user_id, username, args, interactive)
            if not interactive:
                break
            again = input("\nRun another cleanup in this session? [Y/n]: ").strip().lower()
            if again in ("n", "no"):
                break


async def async_main(args: argparse.Namespace) -> None:
    watch = args.watch
    if not watch and not (args.guild or args.channel):
        print("Discord Mass Deleter (Userbot)")
        print("  1) CLI Server / Channel / DM Mass Delete")
        print("  2) In-Discord Trigger Watcher (e.g. 'hmmm 7d')")
        mode_choice = input("Choose mode [1/2]: ").strip()
        if mode_choice == "2":
            watch = True
            custom = input(f"Trigger word [{args.trigger}]: ").strip()
            if custom:
                args.trigger = custom

    token = resolve_token(args.token)

    if watch:
        watcher = GatewayTriggerWatcher(
            token,
            trigger=args.trigger,
            delay=max(0.0, args.delay),
            mode=args.mode,
            log_file=Path(args.log_file),
        )
        await watcher.run()
    else:
        await run_cli_delete(args, token)


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        asyncio.run(async_main(args))
    except KeyboardInterrupt:
        print("\nStopped by user.")
    except (DiscordAPIError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
