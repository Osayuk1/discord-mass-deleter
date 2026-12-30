"""In-Discord trigger command watcher via Discord Gateway v9 WebSocket (no discord.py needed)."""

from __future__ import annotations

import asyncio
import json
import random
import re
from pathlib import Path

import aiohttp

from deleter import DeletionConfig, run_channel_or_dm_deletion, run_guild_deletion
from discord_client import DEFAULT_USER_AGENT, DiscordClient
from filters import SearchFilters, TimeRange, parse_date_bounds, parse_relative_days

GATEWAY_URL = "wss://gateway.discord.gg/?v=9&encoding=json"


def parse_trigger_args(arg_text: str) -> tuple[str, bool, TimeRange] | None:
    """
    Parse text after the trigger word.
    Examples:
      '' / 'all'             -> ('channel', False, all time)
      '7d' / '30-60d'        -> ('channel', False, relative range)
      '2025-05-01 2025-05-10'-> ('channel', False, date range)
      'server 7d'            -> ('guild',   False, relative range)
      'dry 7d'               -> ('channel', True,  relative range)
    """
    tokens = arg_text.strip().split()
    scope = "channel"
    dry_run = False
    remaining: list[str] = []

    for tok in tokens:
        low = tok.lower()
        if low in ("server", "guild"):
            scope = "guild"
        elif low in ("dry", "dryrun", "dry-run"):
            dry_run = True
        else:
            remaining.append(tok)

    if not remaining:
        return scope, dry_run, TimeRange(label="all time")

    if len(remaining) == 1:
        token = remaining[0]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
            return scope, dry_run, parse_date_bounds(token, token)
        return scope, dry_run, parse_relative_days(token)

    if len(remaining) == 2 and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", t) for t in remaining):
        return scope, dry_run, parse_date_bounds(remaining[0], remaining[1])

    return None


class GatewayTriggerWatcher:
    """Listens to your own MESSAGE_CREATE events and runs mass deletion on trigger."""

    def __init__(
        self,
        token: str,
        *,
        trigger: str = "hmmm",
        delay: float = 1.1,
        mode: str = "auto",
        log_file: Path = Path("deleted_messages_log.jsonl"),
    ) -> None:
        self.token = token.strip()
        self.trigger = trigger.strip().lower()
        self.delay = delay
        self.mode = mode
        self.log_file = log_file
        self._active_targets: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def _handle_trigger(
        self,
        client: DiscordClient,
        user_id: str,
        msg: dict,
        scope: str,
        dry_run: bool,
        time_range: TimeRange,
    ) -> None:
        channel_id = msg["channel_id"]
        guild_id = msg.get("guild_id")
        target_key = f"guild:{guild_id}" if (scope == "guild" and guild_id) else f"chan:{channel_id}"

        if target_key in self._active_targets:
            print(f"[Trigger] Already running a job on {target_key}; ignoring duplicate.")
            return

        self._active_targets.add(target_key)
        try:
            # Remove the trigger command message itself
            await client.delete_message(channel_id, msg["id"])

            config = DeletionConfig(
                user_id=user_id,
                filters=SearchFilters(time_range=time_range),
                delay=self.delay,
                dry_run=dry_run,
                mode=self.mode,
                log_file=self.log_file,
            )

            if scope == "guild" and guild_id:
                print(f"[Trigger] Starting SERVER wipe in guild {guild_id} [{time_range.label}]")
                stats = await run_guild_deletion(client, guild_id, config)
            else:
                ch_info = await client.get_channel(channel_id)
                ch_name = (ch_info or {}).get("name") or f"channel-{channel_id}"
                print(f"[Trigger] Starting CHANNEL wipe in #{ch_name} [{time_range.label}]")
                stats = await run_channel_or_dm_deletion(client, channel_id, ch_name, config)

            print(
                f"[Trigger Done] matched={stats.matched} deleted={stats.deleted} "
                f"skipped={stats.skipped} failed={stats.failed}"
            )
        except Exception as exc:
            print(f"[Trigger Error] {exc}")
        finally:
            self._active_targets.discard(target_key)

    async def run(self) -> None:
        """Connect to Discord Gateway and listen until interrupted."""
        async with DiscordClient(self.token) as client:
            me = await client.get_me()
            user_id = me["id"]
            username = me.get("username", user_id)
            print(f"[Watcher] Authenticated as {username} ({user_id})")
            print(
                f"[Watcher] Trigger word: '{self.trigger}' | Examples: "
                f"'{self.trigger} 7d', '{self.trigger} 30-60d', "
                f"'{self.trigger} 2025-05-01 2025-05-10', '{self.trigger} server 7d'"
            )

            backoff = 2.0
            while True:
                try:
                    await self._connect_loop(client, user_id)
                    backoff = 2.0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"[Gateway] Disconnected ({exc}); reconnecting in {backoff:.0f}s...")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)

    async def _connect_loop(self, client: DiscordClient, user_id: str) -> None:
        seq: int | None = None
        hb_task: asyncio.Task[None] | None = None
        headers = {"User-Agent": DEFAULT_USER_AGENT}

        async with client.session.ws_connect(GATEWAY_URL, headers=headers, heartbeat=30.0) as ws:
            async for raw in ws:
                if raw.type != aiohttp.WSMsgType.TEXT:
                    if raw.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break
                    continue

                payload = json.loads(raw.data)
                op = payload.get("op")
                if payload.get("s") is not None:
                    seq = payload["s"]

                if op == 10:  # HELLO
                    interval_sec = payload["d"]["heartbeat_interval"] / 1000.0
                    if hb_task:
                        hb_task.cancel()

                    async def heartbeat() -> None:
                        await asyncio.sleep(interval_sec * random.uniform(0.1, 0.5))
                        while True:
                            await ws.send_json({"op": 1, "d": seq})
                            await asyncio.sleep(interval_sec)

                    hb_task = asyncio.create_task(heartbeat())
                    await ws.send_json(
                        {
                            "op": 2,
                            "d": {
                                "token": self.token,
                                "capabilities": 16381,
                                "properties": {
                                    "os": "Windows",
                                    "browser": "Chrome",
                                    "device": "",
                                },
                                "compress": False,
                            },
                        }
                    )

                elif op == 1:  # HEARTBEAT request
                    await ws.send_json({"op": 1, "d": seq})

                elif op in (7, 9):  # RECONNECT / INVALID_SESSION
                    print(f"[Gateway] Received op {op}; reconnecting...")
                    break

                elif op == 0:  # DISPATCH
                    event_type = payload.get("t")
                    data = payload.get("d") or {}

                    if event_type == "READY":
                        print("[Gateway] Connected and listening for trigger commands (Ctrl+C to stop).")
                    elif event_type == "MESSAGE_CREATE":
                        if data.get("author", {}).get("id") != user_id:
                            continue
                        content = (data.get("content") or "").strip()
                        pattern = rf"^{re.escape(self.trigger)}(?:\s+(.*))?$"
                        match = re.match(pattern, content, flags=re.IGNORECASE)
                        if not match:
                            continue

                        arg_str = match.group(1) or ""
                        try:
                            parsed = parse_trigger_args(arg_str)
                        except ValueError as exc:
                            print(f"[Trigger] {exc}")
                            continue
                        if parsed is None:
                            print(f"[Trigger] Could not parse arguments: '{arg_str}'")
                            continue

                        scope, dry_run, time_range = parsed
                        task = asyncio.create_task(
                            self._handle_trigger(client, user_id, data, scope, dry_run, time_range)
                        )
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)

        if hb_task:
            hb_task.cancel()
