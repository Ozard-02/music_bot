# Architecture

The system is a **lean front ends + short-lived workers** split: the Telegram
bot and the HTTP API are both stdlib-only processes, and every job that needs
SpotiFLAC 5.x runs in its own subprocess.

```
Telegram ──► bot.py (stdlib) ──────────────┐
                                          ├─► SQLite queue (WAL)
Laila ─────► api.py (stdlib) ──search─────┘         │
                 │                                  ▼
                 ├─► api.deezer.com (stdlib)   worker.py ─spawn─► download_job.py
                 │                                              (SpotiFLAC)
                 └─► cover CDN proxy                               │
                                                                  └─► FLAC on disk
```

`search_job.py` (Spotify search subprocess) is legacy: the Laila API no longer
spawns it. Telegram name search still resolves through Spotify inside the
download subprocess.

## Why the split

The old single-process bot (python-telegram-bot + SpotiFLAC) idled at ~252MiB;
after removing the browser stack it dropped to ~89MiB. The floor for one
process is ~46MiB (telegram + httpx stack) plus SpotiFLAC's ~57MiB once
imported. Idle RSS is a hard requirement (see AGENTS.md), so we split:

- **Front ends** (`bot.py`, optional `api.py`) import stdlib only: `asyncio`,
  `json`, `http.client`, `sqlite3`, `http.server`, `fcntl`, `logging`,
  `pathlib`. The API can be a separate process or, with `RUN_API=1`, a daemon
  thread inside the bot container.
- **Subprocesses** (`download_job.py`, `search_job.py`, `session_refresh.py`)
  import SpotiFLAC + its extension runtime. Spawned per job, they exit when the
  job ends, so peak RSS is
  **reclaimed** — no lingering threads, no `_trim_rss` needed for the heavy
  part.

The realistic floor for the stdlib front end on Python 3.14 is ~27-29MiB:
`asyncio` alone is ~6MiB, logging ~3MiB, SQLite ~1.5MiB. The old 15-20MiB
target predates this stack; the hard rule is still "well under the old 89MiB".

## Process split (what runs where)

### Front ends (stdlib only)
| Module | Role |
|--------|------|
| `telegram_client.py` | Raw Telegram Bot API client on `http.client` with two persistent keep-alive connections (one for the long-poll, one locked-shared for sends) |
| `notifications.py` | Durable SQLite notification outbox; failed sends are retried in the background and survive restarts |
| `bot.py` | Message dispatch, command handlers, allowlist, main loop |
| `api.py` | HTTP API for Laila: health/search/queue/cover, Bearer auth, CORS allowlist, Deezer search cache + single-flight; standalone process or `RUN_API` daemon thread in the bot |
| `deezer_search.py` | Stdlib Deezer client: three parallel public-API searches, normalised results, no credentials |
| `queue_manager.py` | SQLite queue (`queue`, `users`, `failed_tracks`); WAL + busy timeout for two processes |
| `worker.py` | Job orchestration; owns `stream_job()`, the shared spawn/stream/watchdog IPC loop used by both downloads and one-shot commands |
| `config.py` | Constants, config.json loading, `.env` loading, logger setup (`silence_spotiflac_loggers` inlined) |
| `resolver.py` | Input parsing only (`parse_inputs`/`format_help`); no SpotiFLAC/difflib in the parent |
| `library.py` | Library paths (user folders, per-user output dir) |
| `playlists.py` | Local `.m3u8` create/empty helpers; no Telegram or SpotiFLAC imports |
| `track_utils.py` | Filename/path sanitization; `TrackMetadata` imported `TYPE_CHECKING` only |

### Notification policy

Telegram delivery is at-least-once: `send_message` retries a transient failure,
then writes the text to `notifications.db`; `bot._flush_outbox()` retries it in
the background and across restarts.  Routine requeues and gateway verification
pauses are silent; the user gets the final result, real failures, Spotify
rate-limit pauses, and session problems.  The keeper alert fires only after two
consecutive failed renewals of a required session that is missing, expired, at
the 24h cap, or within 1h of expiry; partial seeds whose sessions are still
valid are logged but stay silent.  The bot also re-checks `session_status.json`
before sending, so a stale `keeper_status.json` cannot raise a false alarm.

### Subprocesses (SpotiFLAC; spawned per job)
| Module | Role |
|--------|------|
| `download_job.py` | Entry point: reads one JSON spec from stdin, runs the job, emits JSON-lines |
| `search_job.py` | Legacy Spotify search entry point (tests/rollback; the Laila API no longer spawns it) |
| `resolver_match.py` | Fuzzy artist/title matching + `resolve_search` (imports difflib/unicodedata) |
| `deezer_meta.py` | Deezer track/album/playlist metadata → `TrackMetadata`; real artist name lists, album date, ISRC→album lookup for repair |
| `downloader.py` | Download engine (`run_url` for Spotify, `run_deezer` for Deezer): resolution, Deezer album hydration, partition, parallel download, rename, album-consistent cover, in-place tag repair on skip |
| `album_meta.py` | Subprocess-only Deezer album matching/hydration for Spotify-link/search jobs (latest matching edition; ISRC/title scoring; fallback to Spotify) |
| `spotiflac_patch.py` | Import-time monkey-patches (GitHub version-check skip, console/input silencing, MB no-op, ProgressManager neutralization, shared-group `signed_sessions` mode) |
| `session_refresh.py` | Refresh the signed `zarz-v2` sessions over HTTP (no browser); run by the worker every 30 minutes |
| `m3u8.py` | Playlist m3u8 + cover generation (auto-build happens here, not in parent) |
| `flac_utils.py` | FLAC tag read/write, cover embed/dedupe (httpx/mutagen/pillow live here) |
| `scripts/audit_library.py` | Read-only library metadata audit (consistency, duplicate ISRC/title/track, split albums, duplicate artist folders) |
| `scripts/fix_metadata.py` | Album-level `/fixmetadata`: one Deezer album identity per folder, canonical tags/cover, full-path move, LRC sidecars, ISRC dedupe to backups |

### Extension providers and signed sessions

SpotiFLAC 5.x removed the native provider implementations.  Downloads go
through installed JavaScript extensions (`qobuz-web`, `deezer`, `tidal-web`,
`amazon`), so the image includes Node.js.  The extensions
authenticate against the Zarz v2 gateway with a signed session stored in
`~/.spotiflac/signed_sessions/`.

Tag enrichment order is `deezer → apple → soundcloud` (`config.ENRICH_PROVIDERS`,
shared by downloads and `/fixmetadata`): each field is filled by the first
provider that answers.  `downloader._client_kwargs()` passes `transcode_to="flac"`: Tidal may return
lossless FLAC inside an `.m4a` container, while naming, tagging, cover/lyrics
and reconcile in this repo are `.flac`-only.  Every configured extension is
required by `session_refresh.py`; the keeper tracks and renews all four.

A fresh session lasts ~6 hours; a normal refresh extends it by ~4 hours.  The
gateway also enforces an **absolute ~24h lifetime**: the final refresh returns
the same expiry and sets `refresh_after == expires_at`.  The keeper treats
that as `capped` and stops refreshing; forcing another refresh returns
`401 SESSION_INVALID`, which makes SpotiFLAC clear a session that was still
valid for downloads.  A cross-process `flock` serializes
`SignedSessionClient._refresh`; the download subprocesses and the keeper
re-read the session under the lock, so they cannot rotate the secret against
each other.  Because the bot runs as `apps:950` and the keeper connects as
`truenas_admin`, the patch keeps the session directory at `0770` after
SpotiFLAC's `0700` chmod; keeper-copied session files are `0660`.
`worker.py` runs `session_refresh.py` at startup and every 30
minutes, and appends every check to `~/.spotiflac/session_status.jsonl`; the
bot log is `~/.spotiflac/spoty_loop.log`.

The bot never launches a browser.  The first session, and each renewal after
the 24h cap, is created by `scripts/seed_sessions.py` on a browser machine.
`scripts/session_keeper.py` runs there every 15 minutes (systemd user timer), reads
the NAS `session_status.json`, re-seeds when a session is expired, near
expiry, capped, paused by the gateway, or every 3h, and copies the new JSON
files atomically into the NAS volume.  A failed seed counts toward the keeper's
consecutive-failure state only when that provider's existing session is missing,
expired, capped, or within 1h of expiry; healthy partial seeds reset the state,
and a healthy NAS check clears stale failure state.  When the gateway pauses
downloads for verification, the worker defers the queue item until the pause
ends (without consuming a track retry); when a later session refresh succeeds,
deferred verification items are released immediately and the worker wake event
is set.  Ordinary failure backoffs are left untouched.

## IPC protocol

**Job request** — parent writes one JSON line to the child's **stdin**:

```json
{"id": 12, "url": "https://open.spotify.com/...", "type": "link",
 "cfg": {"output_dir": "...", "quality": "LOSSLESS", ...},
 "skip_titles": ["x"], "want_m3u8": true}
```

`type` is `"link"` (URL, spotify: URI, album/playlist/track) or `"search"`
(`artist - song`, any dash kind). Parent closes stdin after writing; the child
reads one line, then runs.

**Events** — child writes JSON lines to **stdout** (one object per line):

| Event | Payload |
|-------|---------|
| `{"event":"progress","done":3,"total":12,"title":"...","provider":"qobuz"}` | one per completed track |
| `{"event":"failure","title":"...","error":"..."}` | one per failed track |
| `{"event":"result","result":{...}}` | **final** line: `DownloadResult.to_dict()` |

The parent treats `result` as the job's end. A nonzero child exit without a
`result` line counts as a crash (failed job, retried by the worker).

**File descriptors** — strict separation:
- **stdout = protocol only.** Logging never goes to stdout.
- **stderr = logs.** Logger writes to stderr and the rotating log file.
- **stdin = job spec** (one line).

This is why `setup_logger` in the child must keep its StreamHandler on stderr.

## Deezer search (HTTP API)

`api.py` calls `deezer_search.search()` in-process for every cache miss:

- Three parallel public-API requests: `/search`, `/search/album`,
  `/search/playlist` on `api.deezer.com`.
- No credentials, no SpotiFLAC import, no subprocess. The parent stays stdlib
  only (`http.client`), so the search peak RSS is the normal ~29MiB instead of
  the old 150–250MiB transient child.
- Results are normalised to `tracks` / `albums` / `playlists`; tracks keep
  their ISRC and Deezer URL.
- Search uses a bounded 8 s deadline and returns **partial results** if one
  endpoint is slow or fails; only an all-endpoint failure raises.
- Search covers are the 250–500 px variants (`cover_medium`/`cover_big`), not
  the 1000 px `cover_xl`; the download path still fetches the large cover.
- The API caches results for `SEARCH_CACHE_TTL` (default 300s, 32 entries;
  expired entries are dropped on insert). Cache keys are case-, accent- and
  whitespace-insensitive, and cache misses are serialised so typing does not
  fan out into parallel requests.
- `/api/search` emits `Server-Timing: search;dur=...` so the client can see
  the server-side cost.
- Failures map to `deezer_unavailable` (502) or `deezer_blocked` (503 plus
  `Retry-After: 1800`) when Deezer reports a quota/429.

The legacy Spotify search path (`search_job.py`, `SpotifyAuth`) remains in the
tree for tests and manual rollback, but `build_runtime` uses Deezer. Telegram
name search is separate and still resolves through Spotify in the download
subprocess.

## HTTP API

| Endpoint | Auth | Notes |
|----------|------|-------|
| `GET /api/health` | Bearer | Token/connectivity check |
| `GET /api/search?q=&limit=` | Bearer | Deezer tracks/albums/playlists, in Deezer's order |
| `POST /api/queue` | Bearer | Canonical Deezer (or Spotify) `track/album/playlist` links, dedupes |
| `GET /api/cover?u=` | none | Deezer/Spotify CDN image proxy |

- Queue writes share `queue.db` with the bot through WAL; `busy_timeout=5000`
  makes the two processes wait instead of failing on a writer lock.
- **Single-container mode:** `RUN_API=1` starts the API in a daemon thread
  inside `bot.py` (default in both compose files and used by the TrueNAS
  `ix-app`, which already runs host networking with a portal on 8099). It
  reuses the bot's `QueueManager` connection and searches run in-process in
  `api.py`. With `RUN_API` unset, the API can run as a separate `python api.py`
  process.
- `API_QUEUE_USER` (default: first Telegram allowlist id, including the legacy
  `TELEGRAM_ALLOWED_USER_ID`) decides whose folder/quality API downloads use
  when the request does not send a `profile`/`quality`.
- Covers are restricted to `*.dzcdn.net`, `*.scdn.co` / `*.spotifycdn.com`,
  fetched without following redirects, capped at 5MiB, and kept in an 8MiB /
  32-entry LRU.
  The endpoint has no auth so `<img>`/expo-image can load it; never expose the
  API port publicly.
- CORS only echoes origins listed in `API_CORS_ORIGINS`; preflights are
  cached for 24 hours (`Access-Control-Max-Age: 86400`).

## Stall watchdog

`worker.stream_job()` reads the child's stdout asynchronously. If no line
arrives for `stall_timeout_seconds` (config, default 1800), or the job exceeds
its overall deadline, the child is SIGKILLed and reaped. Every other exit path
does the same: task cancellation, a broken stdin, or an exception in
`on_event()` (DB/Telegram). `result` is the final protocol line, so there is
nothing left to wait for. This permanently fixes the old "leaked straggler
thread" bug: a dead child's RSS is reclaimed by the kernel, no orphan
processes survive.

## Cross-process in-flight guard

The old `_in_flight` set was process-local. Now each job is its own process,
so overlap protection moves to **`fcntl.flock` lockfiles**:

- One lockfile per track id under `<output_dir>/.inflight/<id>.lock`.
- Child acquires `LOCK_EX | LOCK_NB` before downloading a track; a second job
  for the same track gets `EWOULDBLOCK` -> reports `skipped`, never double-writes.
- Lockfile remains (harmless); `flock` releases automatically on child exit.

## Energy profile (idle)

- Telegram long-poll: one held HTTPS request (`getUpdates?timeout=50`) on a
  persistent keep-alive connection — zero TLS handshakes while idle (the old
  urllib client shook hands on every API call, ~1700/day from polling alone).
- Worker: `asyncio.Event` — wakes instantly when the bot enqueues, otherwise
  sleeps with idle backoff 5s -> 10 -> 20 -> 30s cap. The API writes to SQLite
  from another process/thread and cannot set the event, so the 30s cap is what
  keeps API-queued links responsive (two tiny SELECTs per minute when idle).
- Spotify block: a 406/429 from `*.spotify.com` is tagged `spotify_blocked`
  by the job; the worker then stops dequeuing for `SPOTIFY_BLOCK_PAUSE`
  (30min) instead of letting every item retry against a rate-limited IP.
- Download subprocesses skip SpotiFLAC's import-time GitHub version check
  (one useless HTTPS request per job).
- Session keeper: one tiny refresh subprocess every 30 minutes (three HMAC-signed
  POSTs); no browser and no polling.
- Notification outbox: one SELECT every 30s; a failed send is retried with
  exponential backoff, so a Telegram outage does not lose final results or
  session/keeper alerts.
- QueueManager: one persistent SQLite connection, no polling.
- `gc.freeze()` after startup imports + API thread: permanent objects are
  never rescanned.
- Idle cost is one Telegram long-poll request plus at most one tiny queue
  SELECT every 30s (the API cannot wake the event; bot messages wake it
  instantly). Near-zero CPU.

## RSS budget

Measured after the 5.x migration (Python 3.14.10 base, `RUN_API=1`):
**~36MiB in the container**, ~40MiB on the host for the same parent code. The
SpotiFLAC 5.x dependency tree (fastapi, numpy, pydoll, …) is imported only by
the short-lived download subprocess, never by the parent. `urllib.request`
is no longer in the graph (Spotify credentials use `http.client`), and
`difflib`/`unicodedata` live in `resolver_match.py` (subprocess only).
`MALLOC_ARENA_MAX=2` (Dockerfile/compose) trims glibc arena overhead under
threads.

| Component | RSS |
|-----------|-----|
| python interpreter base | ~12-13MiB |
| stdlib (`logging`, `asyncio`, `sqlite3`, `http.client`, `json`) | ~12MiB |
| parent app code | ~2-3MiB |
| **parent idle total (host)** | **~29MiB** |
| API standalone import | ~27MiB |
| **single container (docker stats, bot + API)** | **~22MiB** |
| subprocess peak (during job) | ~150-250MiB (transient, reclaimed at exit) |
