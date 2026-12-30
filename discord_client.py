"""Async Discord v9 REST client with rate-limit, timeout, DM, and filtered search support."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from filters import TEXT_CHANNEL_TYPES, SearchFilters, datetime_to_snowflake

API_BASE = "https://discord.com/api/v9"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class DiscordAPIError(Exception):
    """Raised on non-recoverable Discord REST errors."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class DiscordClient:
    """Thin async wrapper around Discord REST API v9 for user accounts."""

    def __init__(self, token: str, timeout_seconds: float = 20.0) -> None:
        self.token = token.strip()
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.headers = {
            "Authorization": self.token,
            "User-Agent": DEFAULT_USER_AGENT,
            "Content-Type": "application/json",
        }
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> DiscordClient:
        self._session = aiohttp.ClientSession(timeout=self.timeout, headers=self.headers)
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("DiscordClient must be used inside 'async with'.")
        return self._session

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, Any]] | dict[str, Any] | None = None,
        max_retries: int = 5,
    ) -> tuple[int, Any, aiohttp.LooseHeaders]:
        """Execute a REST call with 429/202/5xx and timeout retries."""
        url = f"{API_BASE}{path}"
        for attempt in range(1, max_retries + 1):
            try:
                async with self.session.request(method, url, params=params) as res:
                    body: Any = None
                    if res.content_length != 0 and res.status != 204:
                        try:
                            body = await res.json(content_type=None)
                        except Exception:
                            body = await res.text()

                    if res.status == 429:
                        wait = 2.0
                        if isinstance(body, dict):
                            wait = float(body.get("retry_after", 2.0))
                        wait = max(wait, 0.25) + 0.15
                        print(f"[Rate limit] Waiting {wait:.2f}s...")
                        await asyncio.sleep(wait)
                        continue

                    if res.status == 202:
                        wait = 2.0
                        if isinstance(body, dict):
                            wait = float(body.get("retry_after", 2.0))
                        wait = max(wait, 1.0)
                        print(f"[Search indexing] Waiting {wait:.1f}s for Discord index...")
                        await asyncio.sleep(wait)
                        continue

                    if res.status >= 500 and attempt < max_retries:
                        wait = min(2.0 * attempt, 8.0)
                        print(f"[Server {res.status}] Retrying in {wait:.0f}s...")
                        await asyncio.sleep(wait)
                        continue

                    return res.status, body, res.headers
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                if attempt >= max_retries:
                    raise DiscordAPIError(0, f"Network error after {max_retries} attempts: {exc}") from exc
                wait = min(2.0 * attempt, 8.0)
                print(f"[Network] {exc} — retrying in {wait:.0f}s...")
                await asyncio.sleep(wait)

        raise DiscordAPIError(429, f"Exceeded {max_retries} retries on {method} {path}")

    async def get_me(self) -> dict[str, Any]:
        status, data, _ = await self._request("GET", "/users/@me")
        if status != 200 or not isinstance(data, dict):
            raise DiscordAPIError(status, str(data))
        return data

    async def get_guilds(self) -> list[dict[str, Any]]:
        guilds: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 200}
            if after:
                params["after"] = after
            status, data, _ = await self._request("GET", "/users/@me/guilds", params=params)
            if status != 200 or not isinstance(data, list):
                raise DiscordAPIError(status, f"Failed to list guilds: {data}")
            guilds.extend(data)
            if len(data) < 200:
                break
            after = data[-1]["id"]
        return guilds

    async def get_dm_channels(self) -> list[dict[str, Any]]:
        """Return open DM and Group DM channels."""
        status, data, _ = await self._request("GET", "/users/@me/channels")
        if status != 200 or not isinstance(data, list):
            raise DiscordAPIError(status, f"Failed to list DMs: {data}")
        return data

    async def get_channel(self, channel_id: str) -> dict[str, Any] | None:
        status, data, _ = await self._request("GET", f"/channels/{channel_id}")
        if status == 200 and isinstance(data, dict):
            return data
        return None

    async def get_guild_channels(self, guild_id: str) -> list[dict[str, Any]]:
        """Fetch text/announcement channels plus active threads for a guild."""
        status, data, _ = await self._request("GET", f"/guilds/{guild_id}/channels")
        if status != 200 or not isinstance(data, list):
            raise DiscordAPIError(status, f"Failed to fetch guild channels: {data}")

        by_id: dict[str, dict[str, Any]] = {}
        for ch in data:
            if ch.get("type") in TEXT_CHANNEL_TYPES:
                by_id[ch["id"]] = ch

        t_status, t_data, _ = await self._request("GET", f"/guilds/{guild_id}/threads/active")
        if t_status == 200 and isinstance(t_data, dict):
            for th in t_data.get("threads", []):
                if isinstance(th, dict) and th.get("id"):
                    by_id.setdefault(th["id"], th)

        channels = list(by_id.values())
        channels.sort(key=lambda c: (c.get("position", 9999), (c.get("name") or "").lower()))
        return channels

    async def fetch_messages(
        self,
        channel_id: str,
        *,
        before: str | None = None,
        limit: int = 100,
    ) -> tuple[int, list[dict[str, Any]]]:
        params: dict[str, Any] = {"limit": limit}
        if before:
            params["before"] = before
        status, data, _ = await self._request("GET", f"/channels/{channel_id}/messages", params=params)
        if status == 200 and isinstance(data, list):
            return status, data
        return status, []

    def _build_search_params(
        self,
        author_id: str,
        filters: SearchFilters,
        *,
        max_id_override: str | None = None,
        offset: int = 0,
        include_channel_filter: bool = True,
    ) -> list[tuple[str, Any]]:
        params: list[tuple[str, Any]] = [
            ("author_id", author_id),
            ("sort_by", "timestamp"),
            ("sort_order", "desc"),
            ("offset", offset),
        ]
        if filters.include_nsfw:
            params.append(("include_nsfw", "true"))
        if include_channel_filter:
            for cid in filters.channel_ids:
                params.append(("channel_id", cid))
        if filters.time_range.start is not None:
            params.append(("min_id", datetime_to_snowflake(filters.time_range.start)))
        effective_max = max_id_override or (
            datetime_to_snowflake(filters.time_range.end) if filters.time_range.end else None
        )
        if effective_max:
            params.append(("max_id", effective_max))
        if filters.content_query:
            params.append(("content", filters.content_query))
        if filters.has_type:
            params.append(("has", filters.has_type))
        if filters.skip_pinned:
            params.append(("pinned", "false"))
        return params

    async def search_guild_messages(
        self,
        guild_id: str,
        author_id: str,
        filters: SearchFilters,
        *,
        max_id_override: str | None = None,
        offset: int = 0,
    ) -> tuple[int, dict[str, Any] | None]:
        params = self._build_search_params(
            author_id,
            filters,
            max_id_override=max_id_override,
            offset=offset,
            include_channel_filter=True,
        )
        status, data, _ = await self._request(
            "GET", f"/guilds/{guild_id}/messages/search", params=params
        )
        if status == 200 and isinstance(data, dict):
            return status, data
        return status, None

    async def search_channel_messages(
        self,
        channel_id: str,
        author_id: str,
        filters: SearchFilters,
        *,
        max_id_override: str | None = None,
        offset: int = 0,
    ) -> tuple[int, dict[str, Any] | None]:
        """Search messages inside a single DM / Group DM channel."""
        params = self._build_search_params(
            author_id,
            filters,
            max_id_override=max_id_override,
            offset=offset,
            include_channel_filter=False,
        )
        status, data, _ = await self._request(
            "GET", f"/channels/{channel_id}/messages/search", params=params
        )
        if status == 200 and isinstance(data, dict):
            return status, data
        return status, None

    async def delete_message(self, channel_id: str, message_id: str) -> tuple[bool, int, float]:
        """Delete a single message. Returns (deleted, status_code, reset_after_seconds)."""
        status, _, headers = await self._request(
            "DELETE", f"/channels/{channel_id}/messages/{message_id}"
        )
        reset_after = 0.0
        if headers.get("X-RateLimit-Remaining") == "0":
            try:
                reset_after = float(headers.get("X-RateLimit-Reset-After", "0"))
            except ValueError:
                reset_after = 0.0
        return status in (200, 204), status, reset_after
