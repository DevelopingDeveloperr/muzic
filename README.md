# Muzic — Telegram Music Bot

A Telegram music bot built with Python 3.11+, `python-telegram-bot`, `yt-dlp`, `ffmpeg`, `libsql-client` (Turso Cloud), `httpx`, and `telegraph[aio]`.

## Features
- **Search & Play:** Searches up to 30 tracks via `yt-dlp` with English-preferred ranking and compact 5-per-page mobile pagination.
- **Link Downloads:** Paste any supported `http`/`https` music link to download and send audio with a live progress bar.
- **Video to Audio:** Send or forward videos (up to 20 MB / 15 min). Uses low-RAM single-threaded FFmpeg stream copy to `.m4a`, falling back to VBR `.mp3`.
- **Storage Channel Caching:** Uploads downloaded tracks to a private Telegram channel and copies them to users with zero re-downloads.
- **Favorites & Playlists:** Persisted in Turso Cloud with 3 default playlists per new user, create/delete modes, and 10-per-page browsing.
- **Lyrics:** Fetches plain lyrics from LRCLIB and publishes Instant View pages on Telegraph (`graph.org` with fallback to `telegra.ph`).

## Requirements
- Python **3.11+**
- **`ffmpeg`** installed and available on `PATH`
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- A [Turso](https://turso.tech/) database (`TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`)

## Local Setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Fill in BOT_TOKEN, TURSO_DATABASE_URL, TURSO_AUTH_TOKEN (and optional STORAGE_CHANNEL_ID)

python bot.py
```

## Optional: Storage Channel Setup
1. Create a private Telegram channel.
2. Add your bot as an **Administrator** with **Post Messages** permission.
3. Set `STORAGE_CHANNEL_ID` in `.env` to the channel ID (starts with `-100...`).

## Docker Deployment
```bash
docker build -t muzic-bot .
docker run --env-file .env muzic-bot
```

## Environment Variables
| Variable | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | Yes | Telegram bot token from `@BotFather` |
| `TURSO_DATABASE_URL` | Yes | Turso database URL (`libsql://...` or `https://...`) |
| `TURSO_AUTH_TOKEN` | Yes | Turso auth token |
| `STORAGE_CHANNEL_ID` | No | Private channel ID (`-100...`) or `@username` for audio caching |
| `DOWNLOAD_DIR` | No | Temp folder for media processing (default: `downloads`) |
| `TELEGRAPH_DOMAIN` | No | Telegraph domain (default: `graph.org`) |
