# Code Structure

```
spoty_loop/
├── bot.py               # Telegram dispatch + handlers + main loop (front end)
├── api.py               # HTTP API for Laila: search/queue/cover (front end;
│                        #   standalone process or RUN_API thread inside bot.py)
├── deezer_search.py     # Public Deezer search, stdlib only (front end)
├── spotify_credentials.py # Telegram-managed Spotify creds (front ends; stdlib)
├── telegram_client.py   # raw Bot API client on http.client keep-alive conns (front end)
├── notifications.py     # durable SQLite outbox + background retry (front end; stdlib)
├── worker.py            # job orchestration + stream_job IPC loop (spawn, JSON-lines, watchdog) (front end)
├── queue_manager.py     # SQLite queue (front ends; stdlib-only, WAL + busy timeout)
├── resolver.py          # input parsing only (front end; no SpotiFLAC/difflib)
├── config.py            # constants, config.json, .env loader, logger (front ends)
├── library.py           # per-user library paths (front ends)
├── playlists.py         # local .m3u8 create/empty helpers (front end; stdlib)
├── track_utils.py       # sanitize/path helpers (front ends; TrackMetadata TYPE_CHECKING)
│
├── download_job.py      # subprocess entry point: stdin spec → JSON-lines events
├── session_refresh.py   # refresh signed zarz-v2 sessions (subprocess; no browser)
├── search_job.py        # legacy Spotify search subprocess (tests/rollback)
├── resolver_match.py    # fuzzy name matching + resolve_search (subprocess only)
├── deezer_meta.py       # Deezer URL → TrackMetadata, ISRC enrichment (subprocess)
├── album_meta.py        # Deezer album matching/hydration for Spotify results (subprocess)
├── downloader.py        # download engine: run_url/run_deezer, partition, rename, cover (subprocess)
├── spotiflac_patch.py   # import-time SpotiFLAC 5.x monkey-patches (subprocess)
├── m3u8.py              # playlist m3u8 + cover (subprocess)
├── flac_utils.py        # FLAC tag/cover utilities (subprocess)
│
├── maintenance.py       # library maintenance: rescan/cover re-embed (subprocess; fix_covers dep)
├── scripts/             # CLI tools (fix_metadata, fix_covers, seed_sessions,
│                        #   session_keeper: re-seed before the 24h cap + copy to NAS;
│                        #   audit_library: read-only metadata consistency report)
├── tests/               # pytest suite
│
├── Dockerfile
├── docker-compose.yml         # local dev (build ., RUN_API=1)
├── docker-compose.truenas.yml # TrueNAS (ghcr image, RUN_API=1)
├── requirements.txt           # subprocess deps (parent needs none)
├── requirements-dev.txt       # test deps (SpotiFLAC as in Dockerfile + pytest plugins)
├── config.default.json
├── .env.example
├── .gitignore
└── *.md (docs)
```

## Import rules (hard)

- **Front-end modules** (`bot.py`, `api.py` and their imports) may import:
  stdlib only, plus sibling front-end modules. Never `from SpotiFLAC import ...`,
  never httpx, never telegram.
- **Subprocess modules** (`download_job.py`, `search_job.py`, `downloader.py`,
  `session_refresh.py`, `flac_utils.py`, …) may import SpotiFLAC + its deps;
  they are never imported by a front end. `scripts/seed_sessions.py` is a
  workstation-only tool (needs a browser) and is not used by the bot.
- Downloads require Node.js + a signed `zarz-v2` session; the worker refreshes
  sessions every 30 minutes from a subprocess. The parent only spawns the refresh
  script, never imports SpotiFLAC.
- `config.py` must NOT import `spotiflac_patch` — the silence loop is inlined
  so the front-end import graph never touches SpotiFLAC.

## Data flow

### Link message
```
bot.py ──handle_message──► resolver.parse_inputs(text)   # one item per line
   ──► queue_manager.enqueue(url, user)
   ──► worker wakes (asyncio.Event)
   ──► worker.spawn("download_job.py"), write JSON spec to stdin
   ──► child: run_url(...) → progress/failure/result JSON-lines on stdout
   ──► worker updates queue rows + bot edits Telegram message
```

Before downloading, `_download_tracks` partitions existing/missing tracks. For
album and track jobs it also verifies `ALBUM`/`ALBUMARTIST`/`TRACKNUMBER`/... on
existing files and rewrites only the wrong core tags (`flac_utils.retag_core_tags`)
— re-adding a link repairs bad tags without downloading audio again. Playlist
jobs skip this because their per-track album context is weaker.

### Search message
```
bot.py ──► queue_manager.enqueue(query, user)
   ──► subprocess job with type="search": resolves via SpotiFLAC, downloads
```

### Laila search tab (HTTP API)
```
Laila ──GET /api/search──► api.py (or RUN_API thread in bot.py) ──cache?──► api.deezer.com (stdlib)
   ◄── tracks/albums/playlists + /api/cover proxy URLs ──┘
Laila ──POST /api/queue──► api.py ──► canonicalise Deezer URL ──► queue_manager.enqueue_unique("link", url, API_QUEUE_USER)
   ──► worker ──► download_job.py ──► deezer_meta.py ──► SpotiFLAC 5.x extensions
```

Telegram links still take the Spotify path: `resolver.parse_inputs` → queue →
`download_job.py` → `run_url` → Spotify metadata. The two metadata sources
share the same extension providers and queue.

### /status
```
bot.py ──► queue_manager.stats(user) ──► sendMessage
```

### /mkplaylist, /fixmetadata and /synclyrics (one-shot subprocess commands)
```
bot.py ──► _run_command_job(spec) ──► worker.stream_job (type=m3u8|fix_metadata|sync_lyrics)
   ──► child: build_m3u8 / fix_library / sync_lyrics
   ──► progress / result JSON-lines on stdout ──► bot edits one Telegram message
```

### /rmplaylist (local, no subprocess)
```
bot.py ──► _rmplaylist(name) ──► reads <user_output>/name.m3u8 (sanitize)
   ──► deletes each listed FLAC + .lrc sidecar, prune_empty_parents
   ──► deletes .m3u8 + .jpg + temp/name_missing.txt
```

Downloads and one-shot commands share `worker.stream_job()`: one implementation
of spawn → stdin spec → stdout JSON-lines → stall/timeout/cancel watchdog.

## Subprocess job spec (stdin, one JSON line)
```json
{"id": 12, "type": "link|search", "url": "...", "cfg": {...},
 "skip_titles": [], "want_m3u8": false}
```

## Subprocess events (stdout, JSON-lines)
```
{"event":"progress","done":3,"total":12,"title":"...","provider":"qobuz"}
{"event":"failure","title":"...","error":"..."}
{"event":"result","result":{...}}   # final line
```
stderr carries logs. A crash (nonzero exit, no `result`) is a failed job.

## Job lifecycle (worker)
1. dequeue next item (asyncio.Event wakeup)
2. build JSON spec, `asyncio.create_subprocess_exec`
3. write spec to stdin, close stdin
4. stream stdout lines; update queue progress + Telegram message
5. watchdog: no line in `stall_timeout` → `proc.kill()`
6. on `result` (or crash): mark queue row, trim idle, backoff
7. `spotify_blocked` failure → pause the whole queue for `SPOTIFY_BLOCK_PAUSE`
</content>
