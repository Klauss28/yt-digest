# yt-digest

Daily digest of new videos from your YouTube subscriptions: RSS -> transcript ->
summary (TL;DR, key points, timestamps, verdict skip / skim / watch) -> Markdown
file and, optionally, Telegram.

Phase 1 of a bigger news digest (Hacker News, Lobsters, CISA KEV, GitHub
Trending and papers come in Phase 2/3).

![Example digest with one video to watch, one to skim and one to skip](docs/images/digest.png)

An example of the message text, made with invented videos.

## How it works

1. `data/subscriptions.csv` (Google Takeout) lists your channels.
2. Each channel's RSS feed (`https://www.youtube.com/feeds/videos.xml?channel_id=...`)
   is polled. No API key, no quota. New videos go into SQLite (`data/ytdigest.sqlite3`).
   Videos older than `MAX_AGE_DAYS` on first sight are stored as backlog and skipped,
   so the first run does not flood you.
3. Transcripts come from `youtube-transcript-api`. Missing transcripts are fine:
   the video is summarised from title and description and marked as such.
   YouTube blocks transcript requests from cloud IPs: run this at home, not on a VPS.
4. One summariser interface, picked by `SUMMARIZER` (default `auto`):
   - `anthropic`: Claude Haiku 5.5 (`claude-haiku-5-5`) with `ANTHROPIC_API_KEY`.
   - `openai`: any OpenAI-compatible endpoint (`LLM_BASE_URL`, `LLM_MODEL`), e.g. Ollama.
   - `offline`: keyword-based extractive summary. No key, no network. Rough.
   LLM failures are retried next run; after 3 failures the offline summary is used.
5. `digest` writes `data/digests/YYYY-MM-DD.md` and sends it to Telegram if
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set. Videos are marked as sent
   only after delivery works.

## Setup (Windows, local)

1. Export subscriptions: <https://takeout.google.com> -> Deselect all -> tick
   "YouTube and YouTube Music" -> "All YouTube data included" -> keep only
   "subscriptions" -> export. Unzip and copy
   `Takeout/YouTube and YouTube Music/subscriptions/subscriptions.csv` to `data/subscriptions.csv`.
2. Create the venv and install:

   ```powershell
   & "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\python.exe" -m venv .venv
   .venv\Scripts\python -m pip install -r requirements-dev.txt
   ```
3. `copy .env.example .env` and fill in what you want (all optional).
4. Run:

   ```powershell
   .venv\Scripts\python -m ytdigest status
   .venv\Scripts\python -m ytdigest run --print
   ```

## Daily run with a Claude scheduled task (no API key)

The Claude desktop app's scheduled task `yt-digest-daily` (12:00 every day, set up
2026-12-09) does the work with your Claude plan instead of an API key:

1. `python -m ytdigest fetch`: RSS + captions.
2. `python -m ytdigest export-pending`: one prompt file per video in `data/claude-inbox/`
   (max 25 per run, newest first; extras get the offline summary).
3. Claude reads each `<video_id>.txt` and writes `<video_id>.json`.
4. `python -m ytdigest import-summaries`, then `python -m ytdigest digest --print`.

It runs only while the app is open and the PC is awake; a missed run happens at
next launch. Edit or pause it under "Scheduled" in the app sidebar.

## Channels and YouTube rate limits

- `data/channels.txt` (optional allow-list): if it exists, ONLY these channels are
  followed, subscribed or not. One per line: a `UC...` id (optionally followed by a
  name), a `youtube.com/channel/UC...` URL, or the exact title from subscriptions.csv.
  YouTube does not export which channels have the bell on, so list them yourself.
  `python -m ytdigest add-channel @handle` resolves a handle/URL and appends it.

- `data/skip_channels.txt`: channel ids or exact titles to leave out (one per
  line, `#` for comments). Their pending videos are dropped from the pipeline.
- YouTube blocks an IP after a quick burst of caption requests (seen after ~37 on
  2026-12-09). So `fetch` waits `TRANSCRIPT_DELAY_SECONDS` (15) between videos and
  takes at most `MAX_TRANSCRIPTS_PER_RUN` (20) per run; on a block it stops and
  retries next run. A new upload still without captions after `TRANSCRIPT_GIVE_UP_HOURS` (24) is summarised from title + description so the digest never stalls; backlog videos keep waiting.

## Your playlists: sign-in and backlog triage

One-time Google sign-in (YouTube scope) so the script can read and edit your own
playlists: put the Desktop OAuth client JSON at `data/client_secret.json`, then
`python -m ytdigest yt-auth`. The token lands in `data/youtube_token.json`. If your
Google project is in **Testing** mode (publishing needs a home page and a
privacy-policy URL), Google asks you to sign in again about every 7 days; rerun `yt-auth` when commands say "not signed in".

Backlog triage puts saved videos through the same transcript + summary pipeline
and adds a "Backlog triage" section to the digest: keep / summary is enough / drop.

```powershell
.venv\Scripts\python -m ytdigest triage-import --playlist Must
# Watch Later is not reachable through the API: use the Takeout CSV
.venv\Scripts\python -m ytdigest triage-import --playlist "Watch later" --csv "data\playlists\Watch later-videos.csv"
```

New uploads always go first; the backlog uses what is left of the daily caps
(20 captions, 25 summaries).

## Telegram bot: playlist buttons and commands

`python -m ytdigest bot` is an always-on listener. On Windows it can run hidden as
a scheduled task, here called **yt-digest-bot** (starts at logon, restarts on
failure, log in `data/bot.log`). It only accepts messages from `TELEGRAM_CHAT_ID`.

- After each digest: **➕ Must / ➕ Later** buttons for new watch/skim videos, and
  **🗑 Remove** buttons for Must videos whose summary was enough or that were dropped.
- Text commands in the bot chat: `must <link or title words>`, `later <...>`,
  `remove <...>` (from Must), `status`, `help`.
- Every digest run copies "keep" verdicts from **Watch later** into **Later**
  (the API cannot touch Watch Later; clear it by hand once copied).
- If the Google sign-in expired (weekly in Testing mode), the bot and the digest
  say so in Telegram: run `python -m ytdigest yt-auth`.

```powershell
Get-ScheduledTask yt-digest-bot            # state
Stop-ScheduledTask yt-digest-bot; Start-ScheduledTask yt-digest-bot   # restart after code changes
```

## Backlog review (separate, by hand)

The daily run handles **new uploads only**. The Must / Watch later backlog is a
separate job you start when YouTube isn't blocking.
Every command takes `--backlog` to work on the backlog instead, e.g.
`python -m ytdigest --backlog fetch --limit 20`. Its report goes to
`data/digests/backlog-<date>.md` and Telegram. Set `BACKLOG_IN_DAILY=true` to
mix both again.

## Commands

| Command | What it does |
|---|---|
| `subs [--csv PATH]` | Load subscriptions.csv into the DB and list channels |
| `add-channel @handle` | Resolve a handle/URL/id and append it to `data/channels.txt` |
| `yt-auth` / `yt-playlists` | Google sign-in / list your playlists |
| `triage-import --playlist NAME [--csv FILE]` | Queue a playlist (or Takeout CSV) for backlog triage |
| `bot [--once]` | Telegram listener for buttons and commands |
| `fetch` | Sync subscriptions, poll RSS, fetch transcripts |
| `summarize` | Summarise videos whose transcript step is done |
| `digest [--no-telegram] [--dry-run] [--print]` | Write today's digest, send to Telegram |
| `export-pending [--limit 25] [--max-chars 40000] [--keep-overflow]` | Write prompts for a Claude session to summarise |
| `import-summaries` | Load the `<video_id>.json` files a Claude session wrote |
| `run` | `fetch` + `summarize` + `digest` |
| `status` | Counts and config (never prints secrets) |
| `loop` | Forever: fetch+summarise every `FETCH_INTERVAL_HOURS`, digest once a day after `DIGEST_HOUR` |

## Docker (home lab)

```bash
cp .env.example .env            # fill in
mkdir -p data && cp /path/to/subscriptions.csv data/
docker compose up -d --build
docker compose logs -f ytdigest
docker compose run --rm ytdigest run --print   # one-off run
```

Local LLM instead of Claude: `docker compose --profile ollama up -d`,
`docker exec ollama ollama pull qwen2.5:7b`, then set
`LLM_BASE_URL=http://ollama:11434/v1` and `LLM_MODEL=qwen2.5:7b` and leave
`ANTHROPIC_API_KEY` empty.

## Tests

```powershell
.venv\Scripts\python -m pytest -q
```

Tests never touch the network (sockets are blocked in `tests/conftest.py`);
RSS, transcripts, LLMs and Telegram are mocked.
