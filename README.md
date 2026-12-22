# MusicBot (rewrite)

**⚠️ Educational purpose only.** Downloads copyrighted music. Know your local laws.

Telegram bot that turns Spotify links into FLAC files via SpotiFLAC 5.x
(Qobuz/Deezer/Tidal/Amazon lossless extension providers).

```
Telegram msg / Laila HTTP API → SQLite queue → worker → subprocess(download_job) → SpotiFLAC → FLAC on disk
```

## Why this rewrite

The previous single-process bot (python-telegram-bot + SpotiFLAC) idled at
~252MiB, ~89MiB after removing the browser stack. This version splits into a
**stdlib-only parent** and a **short-lived subprocess per download job** whose
RSS is reclaimed on exit. Measured idle: **~36MiB for the single container**
(`RUN_API=1`, Python 3.14.10 base). The 5.x SpotiFLAC dependencies live in the
download subprocess, not in the parent. See [ARCHITECTURE.md](ARCHITECTURE.md).

## Features

- Send a Spotify link (track, album, playlist) or search `artist - song` — any
  dash kind works, one item per line, multiple lines queue them all
- Queue commands: `/status`, `/quality`, `/purge`
- Playlist builder: `/mkplaylist <url>` (m3u8 + cover)
- Configurable provider order and quality
- Stall watchdog kills hung subprocesses (no leaked threads)

## Commands

| Command | What it does |
|---------|-------------|
| `/start` | Welcome + help |
| `/status` | Queue stats + recent items |
| `/quality [value]` | Set download quality |
| `/purge` | Clear all queued items |
| `/retry <id>` | Re-queue one failed item and reset its retries |
| `/mkplaylist <url> [name]` | Generate m3u8 from Spotify playlist (name defaults to Spotify title) |
| `/mkplaylist <name>` | Create empty `name.m3u8` (no url) |
| `/fixmetadata [folder]` | Album-level Deezer re-tag + cover, dedupe by ISRC, move to canonical `artist/album` folder inside your library |
| `/audit [folder]` | Read-only metadata consistency report (split albums, mixed covers/UPC/totals, duplicate ISRCs/titles, duplicate artist folders) |
| `/synclyrics [folder] [--force]` | Fetch missing/unsynced lyrics + `.lrc` sidecars only (no re-tag, no moves) |
| `/rmplaylist [name]` | Delete every track in `name.m3u8` (default `Trash`) + prune empty folders |
| `/spotify` | Show Spotify search credential status |
| `/spotify token <token>` | Use a static Spotify access token (official API) |
| `/spotify client <id> <secret>` | Use client credentials (official API, auto-refresh) |
| `/spotify market <IT>` | Optional official-API market |
| `/spotify test` | Validate the configured official credentials |
| `/spotify clear` | Remove them and fall back to anonymous |

## Quick start (local Docker)

```bash
cp .env.example .env   # fill in token + user IDs
docker compose up -d --build
```

## Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `TELEGRAM_BOT_TOKEN` | Yes | — | Bot token from @BotFather |
| `TELEGRAM_ALLOWED_USER_IDS` | Yes* | — | Comma-separated Telegram user IDs (allowlist) |
| `TELEGRAM_ALLOWED_USER_ID` | Yes* | — | Legacy single-user fallback |
| `QUEUE_DB_PATH` | No | `./queue.db` | Queue database path |
| `SPOTIFY_CREDENTIALS_PATH` | No | `~/.spotiflac/spotify.json` | Credentials file written by `/spotify` |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | No | — | Official Spotify app credentials (fallback if the file is empty) |
| `SPOTIFY_ACCESS_TOKEN` | No | — | Static official token (fallback if the file is empty) |
| `SPOTIFY_MARKET` | No | — | Optional market for official search (e.g. `IT`) |
| `RUN_API` | No | off (on in compose) | Start the HTTP API inside the bot process/container (`1`) |
| `API_PORT` | No | `8099` | API listen port |
| `API_BIND` | No | `0.0.0.0` | API listen address |
| `API_TOKEN` | API only | — | Bearer token Laila must send |
| `API_CORS_ORIGINS` | No | — | Exact web origins allowed to call the API |
| `API_QUEUE_USER` | No | first allowed Telegram id | Whose folder/quality API downloads use |

*One of the two must be set.

### Spotify search credentials

These credentials affect Telegram name search and the legacy Spotify API path
only. The Laila Deezer tab needs no credentials. Telegram search works without
any Spotify credentials: it uses SpotiFLAC's anonymous web token. If Spotify
starts rate-limiting it, add official credentials from Telegram (no user login
needed):

```text
/spotify client <client_id> <client_secret>   # recommended, auto-refreshed
/spotify token <access_token>                 # short-lived alternative
/spotify market IT                            # optional
/spotify test
/spotify clear                                # back to anonymous
```

- Checks are appended to `~/.spotiflac/session_status.jsonl`; the app log
  is `~/.spotiflac/spoty_loop.log` (both survive container updates).
- The bot writes `~/.spotiflac/spotify.json` (mode 0600) and deletes the
  command message that contained the secret, when Telegram allows it.
- The API re-reads the file on the next search: no restart needed.
- File values override `.env`; without either, anonymous is used.
- The token/secret never reaches Laila or the logs.
- Official credentials are only for search; downloads use SpotiFLAC 5.x
  extension providers.

### Download sessions (SpotiFLAC 5.x)

Download providers are JavaScript extensions, so the image includes Node.js and
uses a signed `zarz-v2` session (no Spotify/Qobuz account needed). Create the
first session once on a machine with a browser:

```bash
python scripts/seed_sessions.py --data-dir ~/.spotiflac
# copy ~/.spotiflac/signed_sessions/zarz-v2-*.json to the server's volume
```

The worker checks/refreshes the sessions every 30 minutes from `session_refresh.py`
(no browser), but the gateway hard-caps a session at ~24h. Run
`scripts/session_keeper.py` on the browser machine, ideally from the
`scripts/systemd/` user timer, to re-seed before the cap and copy the new JSON
files to the server. If a session is missing/expired the worker sends a
Telegram warning. A partial keeper seed is only alerted when a required session
is missing/expired or within 1h of expiry; benign retries stay silent. Sessions
are per installation/extension version, so an extension update may require a
fresh seed.

Provider order, quality, and download options go in `~/.spotiflac/config.json`.
Metadata enrichment is Deezer-first (`deezer → apple → soundcloud`), so
Deezer fields (genre, label, credits, UPC, HD cover) win and Apple/SoundCloud
only fill gaps.  Spotify-link/search downloads are also matched to Deezer album
metadata when available, so artist/album spelling, track totals, UPC, date and
cover stay consistent with Laila/Deezer downloads; existing artist folders
matching case/punctuation-insensitively are reused.  Setting `"commandsFolder": "esplor02_Music"` makes the Telegram file commands
(`/mkplaylist`, `/fixmetadata`, `/synclyrics`, `/rmplaylist`) operate on that
library folder; downloads still go to the Telegram user's own folder.
The default chain is `qobuz, deezer, tidal, amazon`.  Tidal can return
lossless FLAC inside an `.m4a` container, so downloads ask SpotiFLAC to
transcode to FLAC; the library and maintenance tools stay FLAC-only.  Every
configured provider needs its own signed session; the keeper renews all four.

## HTTP API (Laila search tab)

`api.py` is an optional stdlib-only HTTP service on top of the same queue. It
powers the Deezer search tab in Laila: type a title, pick one result, queue it
for download. Searches call the public Deezer API directly from `api.py`, so the
API process never imports SpotiFLAC and needs no music-service credentials.
Downloads still use SpotiFLAC 5.x's Qobuz/Deezer/Tidal/Amazon extension
providers; Laila sends Deezer links, while Telegram keeps accepting
Spotify links with Spotify metadata.

```bash
# .env: API_TOKEN=...  (required)
python api.py
```

The compose files run it inside the bot container: `RUN_API=1` starts the API
in a daemon thread, so one process serves Telegram and HTTP on `8099`. This is
also the single-container mode used by the TrueNAS `ix-app` (host network +
portal on 8099). The standalone `python api.py` process remains supported.
Search runs in-process in both modes; `search_job.py` is retained only for the
legacy Spotify path and its tests.

| Endpoint | Auth | Purpose |
|----------|------|---------|
| `GET /api/health` | Bearer | Connectivity/token check |
| `GET /api/search?q=...&limit=20` | Bearer | Deezer tracks/albums/playlists/artists |
| `GET /api/artist/{id}?limit=100` | Bearer | Artist metadata + album discography |
| `GET /api/album/{id}?limit=1000` | Bearer | Album metadata + ordered tracks |
| `POST /api/queue` | Bearer | Queue canonical Deezer links (Spotify still accepted) |
| `GET /api/cover?u=...` | none | Deezer/Spotify CDN image proxy (allowlist) |

`POST /api/queue` takes `{"urls": [...], "profile": "espo", "quality": "LOSSLESS"}`.
`profile` is the Laila/Navidrome username: the worker resolves it to
`{profile}_Music` under the music root. `quality` is one of
`DOLBY_ATMOS`, `HI_RES_LOSSLESS`, `LOSSLESS`, `HIGH`, `LOW`; omit it to keep the
server/user default. The fields are optional, so older clients keep the
`API_QUEUE_USER` behaviour. The API token is shared: `profile` is addressing,
not authentication.

```bash
curl -H "Authorization: Bearer $API_TOKEN" \
  "http://localhost:8099/api/search?q=one%20more%20time"
```

- Search results are Deezer's own order (no best-match resolver): the caller
  picks. `queued`/`duplicates`/`invalid` come back from `/api/queue`.
- Search is cache-friendly (5 min, accent/case/space insensitive) and returns
  partial results if one Deezer endpoint is slow or fails. `/api/search` also
  emits `Server-Timing: search;dur=...`.
- Deezer and Spotify links are canonicalized (locale/query removed) so the same
  track dedupes.
- The cover endpoint is open but only fetches `*.dzcdn.net`, `*.scdn.co` or
  `*.spotifycdn.com` images, with a size cap and no redirects, so `<img>` works
  without a token.
- Keep it on LAN/Tailscale. Do not expose this port to the public internet.
- Web clients need an exact origin in `API_CORS_ORIGINS`.

## Docs

- [ARCHITECTURE.md](ARCHITECTURE.md) — process split, IPC protocol, RSS budget
- [STRUCTURE.md](STRUCTURE.md) — module map, import rules, data flow
- [PLAN.md](PLAN.md) — phased roadmap
- [METADATA.md](METADATA.md) — the "split album" problem and /fixmetadata
- [DEPLOYMENT.md](DEPLOYMENT.md) — local Docker, TrueNAS, CI/CD

## Disclaimer

This project is for educational purposes only. Downloading copyrighted music
may violate terms of service or laws in your jurisdiction. The authors assume
no liability for how you use this software.
</content>
