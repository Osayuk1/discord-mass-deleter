# Discord Mass Deleter (Userbot)

Updated Python 3.14+ tool for mass-deleting **your own** Discord messages in any server or DM via either an interactive/scriptable **CLI** or an **in-Discord trigger watcher** (`hmmm`).

## Features
- **Zero deprecated dependencies**: Uses Python stdlib (`datetime.fromisoformat`, `timezone.utc`) + `aiohttp>=3.10`.
- **Server, Channel & DM Pickers**: Lists your servers, lets you pick **all** or **specific channels/threads** (`1,4,7`), or browse your **DMs / Group DMs** directly.
- **Server-Side Filtered Search + Unindexed Recent Check**:
  - Uses Discord's search API with `author_id`, `channel_id`, `include_nsfw=true`, `min_id`/`max_id`, `content` keyword, `has` (`file`/`image`/`video`/`link`/`embed`), and `pinned=false`.
  - Leaves upper `max_id` uncapped for `"last N days"` and `"all"` so messages sent right now are never excluded, and checks the newest pages of selected channels/DMs to catch brand-new unindexed messages.
  - When a filtered search returns `0`, probes once without extra filters so you know if older messages exist in that target.
- **Dry-Run → Delete & Session Loop**: Preview matched messages and per-channel counts first, delete those cached matches immediately if approved, and loop across multiple servers/channels without re-entering your token.
- **In-Discord Trigger Watcher (`--watch`)**: Connects over Discord Gateway v9 WebSocket and listens only to your own messages.

## Setup
```bash
pip install -r requirements.txt
```

## Usage

### Interactive Menu (CLI or Watcher)
```bash
python3 disdelete.py
```

### Direct CLI Examples
```bash
# Preview messages from the last 7 days in a server without deleting
DISCORD_TOKEN="your-token" python3 disdelete.py --guild 123456789012345678 --days 7d --dry-run

# Filter to specific channel IDs and a keyword inside a server
python3 disdelete.py --guild 123456789012345678 --channels 111111,222222 --contains "hello" --days 30d

# Delete only image/file messages in a DM or channel
python3 disdelete.py --channel 987654321098765432 --has file --all

# Delete messages between two UTC dates (inclusive), skipping pinned messages
python3 disdelete.py --guild 123456789012345678 --start 2025-05-01 --end 2025-05-10 --skip-pinned
```

### In-Discord Trigger Watcher (`--watch`)
```bash
python3 disdelete.py --watch --trigger hmmm
```
Then send any of these in Discord (the trigger message itself is deleted first):
- `hmmm 7d` — delete your messages from the last 7 days in that channel
- `hmmm 30-60d` — delete your messages from 30–60 days ago in that channel
- `hmmm 2025-05-01 2025-05-10` — delete within a UTC date range in that channel
- `hmmm all` — delete all your messages in that channel
- `hmmm server 7d` — delete your messages from the last 7 days across the **entire server**
- `hmmm dry 7d` — preview matching messages in the terminal without deleting

## Disclaimer
Automating a user account ("self-bot" / userbot) violates Discord's Terms of Service. Keep `--delay` conservative (default `1.1s`) and use at your own risk.
