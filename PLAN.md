# PLAN

This repo is the stdlib-only parent + subprocess-per-download rewrite (merged
from the `music_bot_rewrite` scratch directory). Primary goals: **minimal idle
RAM and energy** (see AGENTS.md hard rules). Port proven modules from the old
single-process implementation's git history — don't reinvent.

## Phase 1 — Docs + scaffold (DONE)
- [x] MD files: README, AGENTS, ARCHITECTURE, STRUCTURE, METADATA, DEPLOYMENT, PLAN
- [x] Fresh git repo initialized on `main`
- [x] Skeleton: Dockerfile, docker-compose*, requirements, .env.example, .gitignore, config.default.json

## Phase 2 — Port parent (stdlib only)
- [x] `config.py` — drop `spotiflac_patch` import; inline the silence loop
- [x] `queue_manager.py` — port as-is (already stdlib)
- [x] `track_utils.py` — `TrackMetadata` via `TYPE_CHECKING` only
- [x] `library.py` — port as-is
- [x] `resolver.py` — keep `parse_spotify_url`/`format_help`; search resolution moved to subprocess (`resolve_search` lazy-imports SpotiFLAC)
- [x] `telegram_client.py` — raw getUpdates/sendMessage/editMessageText (new)

## Phase 3 — Bot + worker (parent)
- [x] `bot.py` — dispatch on raw Telegram client, allowlist, handlers
- [x] `worker.py` — spawn subprocess, JSON-lines stream, stall watchdog, backoff
- [x] flock in-flight guard (cross-process track locks)

## Phase 4 — Subprocess (SpotiFLAC side)
- [x] `download_job.py` — stdin spec -> stdout JSON-lines (new)
- [x] `downloader.py` — port run_url + cover/rename; add flock guard
- [x] `spotiflac_patch.py` — port as-is
- [x] `m3u8.py` — port; auto-build runs inside subprocess
- [x] `flac_utils.py` — port as-is

## Phase 5 — Tests
- [x] Port queue_manager/library/track_utils/resolver tests
- [x] telegram_client tests (mock HTTP)
- [x] download_job subprocess tests (spec -> events) — verified via IPC driver
- [x] worker tests (spawn, watchdog kill)
- [x] Full suite green: `261 passed` (parent import chain verified stdlib-clean; IPC + flock verified live)

## Phase 5b — One-shot commands (DONE)
- [x] `/mkplaylist <url> [name]` — subprocess command type `m3u8`, streams result event
- [x] `/fixmetadata [folder] [--lyrics]` — subprocess command type `fix_metadata`, streams per-folder progress + result
- [x] `bot._run_command_job` — spawn download_job.py, progress-edits a single Telegram message, stall watchdog
- [x] `maintenance.py` ported (fix_covers dependency; was silently broken in the rewrite)
- [x] Tests: command protocol verified live (progress→result events); bot handler tests green

## Phase 6 — Local Docker
- [x] Dockerfile (SpotiFLAC + pydoll lib, no browser)
- [x] `docker compose up -d --build`, run bot
- [x] Measure idle RSS — measured **~15MiB parent / ~31MiB container** (was ~252MiB)
- [x] End-to-end: queue a link, watch FLAC appear (13/13 ok)

## Phase 6b — RSS/KISS pass (DONE)
- [x] `telegram_client.py` on `http.client` with two keep-alive connections
      (dedicated long-poll + locked short-call slot) — parent 29.4 → 26.2MiB,
      zero per-call TLS handshakes (~1700/day eliminated)
- [x] `worker.stream_job()` shared IPC loop: downloads + one-shot commands use
      one spawn/stream/watchdog implementation; fixes child not killed on
      worker stall/timeout and on command-job cancellation
- [x] `MALLOC_ARENA_MAX=2` (Dockerfile + compose files)
- [x] `gc.freeze()` after startup in bot.main()
- [x] tests/test_stream_job.py: real-subprocess coverage of the IPC loop
- [x] Full suite green: 271 passed

## Phase 6c — Provider matching guards (DONE)
- [x] `spotiflac_patch._patch_provider_matching()` — reject fuzzy Qobuz/Deezer
      candidates that don't match title/artist (and ISRC/duration when available)
- [x] Log rejected candidates at WARNING (`spoty_loop.patch`)
- [x] `resolver.best_track_match` scores the title too (same-artist wrong song fix)
- [x] Tests: real false candidates (Noi no/Articolo 31), resolver title hint
- [x] E2E: track `1ucxAsJ9oqhyVWBYQ7vzUA` → provider `deezer`, 297.6s, ISRC
      `ITA270200113` (Qobuz candidate correctly rejected)

## Phase 7 — Lenient Telegram input parsing (DONE)
- [x] `resolver.split_search()` — separator is any dash: en/em dashes always
      separate, a plain hyphen only when not glued to words (AC-DC intact);
      shared by `parse_input` and `resolve_search` (legacy ' - ' rows fine)
- [x] `parse_inputs()` — one item per line: paste several artists/tracks at
      once; links recognized inside prose; `bot._handle_text` queues each line
      and replies with one batch summary (single line keeps the old reply)
- [x] Link regex is extraction, not fullmatch: spotify: URIs, play.spotify.com,
      URLs wrapped in text, ?si= share fragments, intl-<lang> segments
- [x] Lenient name matching: token-based artist matching (Daft Punk feat.
      Pharrell, Simon & Garfunkel) + difflib similarity fallback; unresolved
      album names no longer fall back to albums[0]
- [x] Tests: 344 passed (split_search, parse_inputs, URIs, lenient matching,
      bot batch flow); docs synced

## Phase 7b — Spotify rate-limit handling (DONE)
- [x] 2026-11-07: TrueNAS got 406 from open.spotify.com for every link
      (metadata_error); cleared by itself — IP rate-limit, not a code bug.
      Embed-page fallback rejected (no ISRC → unsafe provider matching).
- [x] `downloader.is_spotify_block()` tags 406/429 from spotify.com as
      `spotify_blocked` (track path + job crash path)
- [x] Worker pauses the whole queue for `SPOTIFY_BLOCK_PAUSE` (30min) and
      requeues the item with at least that delay
- [x] `spotiflac_patch._skip_github_version_check()` — no api.github.com
      request per download subprocess
- [x] Real cause of the "keeps failing" after the block cleared: SpotiFLAC
      uses `timeout_s` for both the per-track budget and each provider's httpx
      timeout. A hung Qobuz stream ate the full 100s, Deezer never ran.
      `_patch_provider_timeout()` caps providers at `PROVIDER_IO_TIMEOUT` (30s);
      `PER_TRACK_TIMEOUT` raised 100 → 180s so fallbacks fit in the budget.
- [x] Tests: 393 passed

## Phase 7c — Lyrics maintenance (DONE)
- [x] `/synclyrics` (was: keep any existing lyrics) now upgrades embedded
      unsynced lyrics when the provider chain returns a timestamped version;
      plain replacements never overwrite existing lyrics. `--force` unchanged.
- [x] `flac_utils.has_lrc_timestamps()` shared by `read_lrc` and sync_lyrics
- [x] Tests: 396 passed

## Phase 8 — HTTP API for the Laila Spotify tab (DONE)

Approved exception to the parent's stdlib-only rule: `api.py` is a separate
stdlib-only process; SpotiFLAC stays in the short-lived `search_job.py`
subprocess. Shared queue DB via WAL.

- [x] `search_job.py` — stdin `{query, limit}` -> stdout one JSON object;
      `sync_extensions=False`, no GitHub check, block detection (406/429).
- [x] `api.py` — `health`, `search`, `queue`, `cover` endpoints; Bearer token;
      CORS allowlist; search cache + single-flight; canonical Spotify links.
- [x] Cover proxy: strict `*.scdn.co` / `*.spotifycdn.com` allowlist, no
      redirects, size cap, in-memory LRU.
- [x] `QueueManager` busy timeout for the second process.
- [x] `.env.example`, README, DEPLOYMENT, ARCHITECTURE, STRUCTURE updated.
- [x] `docker-compose.yml` + `docker-compose.truenas.yml`: second service.
- [x] Tests: auth, search cache, queue dedupe/invalid, cover allowlist, CORS;
      full suite green (435 passed).
- [x] Commit (2190d5d); push/deploy pending.

## Phase 8b — Telegram-managed Spotify credentials (DONE)

- [x] `spotify_credentials.py` — atomic 0600 JSON in `~/.spotiflac`, file values
      override `.env`, safe status (no token/secret).
- [x] Bot `/spotify` commands: status, token, client, market, test, clear;
      deletes the command message that contained a secret.
- [x] API re-reads the file on every search; client credentials refresh + one
      401 retry; anonymous stays the fallback.
- [x] `search_job.py` official Web API path (stdlib urllib) + normalization;
      anonymous path unchanged.
- [x] Docs/env/compose notes; tests 461 passed.
- [x] Commit; push/deploy pending (the TrueNAS image must include this build).

## Phase 8c — Single-container API for TrueNAS ix-app (DONE)

- [x] `RUN_API=1` starts the API in a daemon thread inside `bot.py`; default
      command stays `python bot.py`, so the TrueNAS `ix-app` needs only the env
      var (host networking + portal 8099 already configured).
- [x] `api.build_runtime` / `start_api_thread` extracted; separate `api.py`
      process still works for docker-compose.
- [x] `API_QUEUE_USER` honours the legacy `TELEGRAM_ALLOWED_USER_ID`.
- [x] Test: thread mode serves `/api/health`; legacy user mapping. 462 passed.
- [x] Release `v1.1.0` tag pushed; CI builds the image.
- [ ] Update the TrueNAS app image tag + `RUN_API=1`.

## Phase 9 — TrueNAS
- [x] `docker-compose.truenas.yml` (ghcr image, /mnt/pool volumes) — single
      service with `RUN_API=1`, port 8099.
- [ ] Deploy and verify on TrueNAS

## Phase 10 — CI/CD
- [x] GitHub Actions: pytest on push + build/push ghcr on main

## Phase 11 — KISS/RSS pass (DONE)

- [x] `spotify_credentials.py` on `http.client`: `urllib.request` no longer
      enters the parent; host bot idle 31.0 → 29.1 MiB.
- [x] API caches bounded: search 32 entries + expiry purge, covers 8 MiB.
- [x] `gc.freeze()` after the API thread and Bot construction.
- [x] Compose runs one service (`RUN_API=1`); standalone `python api.py` stays.
- [x] `QueueManager.reset_running()` is explicit and bot-only; an API restart
      can no longer requeue a live job.
- [x] `stream_job()` always kills/reaps the child, including `on_event`
      exceptions and broken stdin.
- [x] Worker idle poll capped at 30s (API-queued links start promptly).
- [x] `RUN_API` reuses the bot's `QueueManager`; unread HTTP bodies close the
      connection.
- [x] Architecture guard test: the parent never imports SpotiFLAC/httpx/
      telegram/mutagen/PIL/urllib.request.

## Phase 12 — Order/tidy pass (DONE)

- [x] `playlists.py`: `/mkplaylist` empty creation and `/rmplaylist` filesystem
      logic extracted from `bot.py`, with direct tests.
- [x] Shared `_command_folder()` / `_command_error()` helpers; allowlist
      parsing moved to `config.allowed_user_ids()`.
- [x] Removed dead paths: async in-flight lock, `DownloadResult.from_dict`,
      duplicate log silencer, m3u8 event, `Worker._active`, `_handle_no_failures`.
- [x] `file_log_path()` replaces `logger.handlers[0]`; `prune_history()` runs
      at bot startup, not in every `QueueManager`.
- [x] `resolver_match.py`: `difflib`/`unicodedata` stay out of the parent.
- [x] Host parent idle ~28.7 MiB; test suite green.

## Phase 13 — Deezer search + Deezer-native downloads for Laila (DONE)

Goal: the Laila tab searches Deezer instead of Spotify and queues Deezer links.
Downloads use Deezer metadata but the same SpotiFLAC provider chain
(Qobuz/Deezer/Amazon). Telegram keeps Spotify links and Spotify metadata.
Search stays in the stdlib parent; no SpotiFLAC import and no subprocess.

- [x] `deezer_search.py` (front end, stdlib): track/album/playlist search,
      three parallel `api.deezer.com` calls, stable API shape.
- [x] `api.py`: `/api/search` uses Deezer; canonical Deezer queue URLs;
      `*.dzcdn.net` cover allowlist; runtime logs say `search=deezer`.
- [x] `deezer_meta.py` (subprocess): parse `deezer.com/{track,album,playlist}`
      and map to `TrackMetadata`; `/track/{id}` for ISRC, track/disc numbers;
      `/album/{id}` for album artist, total tracks, label/UPC.
- [x] `downloader.py`: `run_deezer`, per-track metadata download through
      `_run_worker_async`, shared `_download_tracks`, generic ID for rename.
- [x] `download_job.py`: route Deezer links to `run_deezer`; no Spotify m3u8
      for Deezer jobs.
- [x] `flac_utils.py`: recognise Deezer track URLs in the `URL` tag for the
      duplicate-rename check.
- [x] Tests: `test_deezer_search.py`, `test_deezer_meta.py`, API queue/cover
      additions, download-job routing; architecture guard still green.
- [x] Docs: README, ARCHITECTURE, STRUCTURE, PLAN.
- [x] Full pytest green (506 passed); commit pending.
- [ ] Deferred: Deezer ARL download fallback. SpotiFLAC's Deezer provider does
      not read ARL today; adding a gw-light/license-token provider is a
      separate medium task.

## Phase 13b — Search polish (DONE)

- [x] Medium covers for list results (`cover_medium`/`cover_big`); the download
      path keeps `cover_xl`.
- [x] Partial results: an 8 s search deadline; one slow/failed endpoint no
      longer fails the whole search.
- [x] Search cache default 60 s → 300 s and accent/case/whitespace-insensitive
      keys.
- [x] `Server-Timing: search;dur=...` on `/api/search`.
- [x] CORS preflight cache 600 s → 86400 s.
- [x] Tests for partial results, cover size, cache normalisation and
      `Server-Timing`.

## Phase 13c — Deezer track-list pagination + playlist paths (DONE)

Real `/tmp` download tests found two silent truncations and one wrong folder:

- `/album/{id}` embeds at most 25 tracks; the dedicated
  `/album/{id}/tracks?limit=500&index=...` returns the whole album (314 in the
  Mozart box-set test).
- `/playlist/{id}` embeds at most 400 tracks; its `/tracks` endpoint paginates
  via `next` (1288-track playlist).
- Playlist downloads were written under an extra `Deezer/` collection folder
  because `_download_metadata` passed `collection_name="Deezer"` and
  `is_playlist=True`.

- [x] `deezer_meta._get_tracks_pages()`: follow `next`, dedupe by track id,
      cap at 5000, and log a warning when Deezer reports more tracks than it
      returns.
- [x] `_album_tracks()` uses the paginated `/album/{id}/tracks` list, keeps the
      full `/track/{id}` details for contributor/ARTIST metadata.
- [x] `_playlist_tracks()` uses the paginated `/playlist/{id}/tracks` list and
      avoids per-track detail calls (the list already has ISRC).
- [x] `_download_metadata()` passes `collection_name=""` and
      `is_playlist=False`; playlist files land in the expected path.
- [x] Tests: 27-track album keeps all 27, 1288-track playlist pagination,
      mismatch warning, empty collection name.
- [x] Real `/tmp`: track 27/27 of “1 (Remastered 2015)” downloaded with
      `TRACKNUMBER=27`, `TRACKTOTAL=27`; playlist track landed in the expected
      path with `ok=1`; 314-track album list returned 314.
- [x] Full pytest green (512 passed).
- [x] Note: a 1288-track playlist returned 1287 tracks (one entry unavailable
      from Deezer); the warning is logged and the remaining tracks download.

## Deferred (explicit, not forgotten)
- `/fixmetadata` and `/mkplaylist` are subprocess-triggered commands (port the
  scripts behind a subprocess call); not part of the core download path.
- `maintenance.py`/scripts stay CLI tools runnable against the subprocess env.

## Phase 15 — SpotiFLAC 5.x migration (2026-11-24)

The old 1.6.0 native providers were retired upstream (`v1/dl` returns 410
`V1_RETIRED`, Antra keys retired, several mirrors have no DNS). 5.x removed
the native providers entirely: every download now goes through a JS extension.

- [x] Pin `SpotiFLAC==5.0.6` in `Dockerfile` + `requirements-dev.txt`.
- [x] Install Node.js in the image (the extension runtime needs it).
- [x] Update `parse_spotify_url` imports to `SpotiFLAC.core.spotify_metadata`.
- [x] Shrink `spotiflac_patch.py` to the 5.x-compatible subset (GitHub skip,
      console/input silencing, MusicBrainz no-op, ProgressManager).
- [x] Provider tracking from `_downloader._last_results`; propagate the real
      error text instead of always `download_failed`.
- [x] Add `session_refresh.py`: refresh `zarz-v2` sessions every 2h in the
      worker, no browser; notify Telegram when a session is missing/expired.
- [x] Add `scripts/seed_sessions.py`: one-off browser seed on a workstation.
- [x] Tests updated for 5.x (`487 passed` with `.venv` 5.0.6).
- [x] Integration: Deezer link downloaded via `ext:deezer`; Spotify link via
      `ext:qobuz-web`; Docker image (Node 20.19.2, SpotiFLAC 5.0.6) downloaded
      a track with mounted sessions and no browser.
- [x] Document the one-time session seed + TrueNAS volume requirement.

## Phase 16 — 1.2.1 hardening (2026-11-25)

- [x] Duplicate link resend now requeues a queued item (clears retries and
      `failed_tracks`) instead of replying "already queued"; running items are
      left alone.
- [x] Session keeper checks immediately at worker startup (then every 2h).
- [x] `session_refresh.py` emits a JSON summary; Telegram warnings distinguish
      missing extensions, expired sessions and transient refresh errors.
- [x] Pin `pydoll-python==3.0.1` in the Dockerfile and tests.
- [x] Tests: 495 passed.

## Phase 17 — 1.2.2 session resilience (2026-11-26)

- [x] `is_permanent_failure`: mixed provider errors (one permanent, one
      "verification paused") stay retryable instead of giving up immediately.
- [x] Session keeper runs every hour (was 2h) and warns on refresh failure.
- [x] `session_refresh.py` retries the refresh 3x and verifies the expiry
      actually moved; a silent network failure no longer looks healthy.
- [x] Give-up message no longer claims "after 10 attempts" for permanent
      failures.
- [x] Tests: 496 passed.

## Phase 18 — 1.2.3 session diagnostics (2026-11-27)

- [x] `session_refresh.py` writes `~/.spotiflac/session_status.json` after
      every check (states, expiry timestamps, errors; no session secrets).
- [x] `SESSION_REFRESH_INTERVAL` env override lets another machine own the
      refresh without changing code.
- [x] Used to determine whether the NAS can refresh a session created on the
      workstation.

## Phase 19 — 1.2.4 refresh hardening (2026-11-28)

- [x] Cross-process `flock` around `SignedSessionClient._refresh`; re-read the
      session under the lock and skip if another process already refreshed.
- [x] Keep a JSONL history of every session check; the single status file was
      overwriting the exact refresh error.
- [x] Persist `spoty_loop.log`/`api.log` on `~/.spotiflac` so errors survive
      container updates.
- [x] Keeper checks every 30 minutes (was 1h) and retries each due refresh 3x.
- [x] Verified two concurrent `--force` refreshes: both active, no 401.
- [x] Tests: 496 passed.

## Phase 20 — 1.2.5 refresh lead (2026-11-29)

Root cause of the recurring expiry: the gateway returned
`refresh_after == expires_at` for some refreshes.  The keeper trusted
`refresh_after`, waited until expiry, and by the next check the session was
already dead.  The 1.2.4 lock/status did not touch that due calculation.

- [x] `_refresh_due()` enforces a 2h lead from `expires_at`; a
      `refresh_after` at/after expiry can no longer defer the renewal.
- [x] The cross-process refresh wrapper uses the same lead.
- [x] Tests for equal timestamp, 1h/3h before expiry, past refresh_after.
- [x] Full suite: 505 passed (includes the artist search feature on main).

Deployed 2026-11-29: NAS check at 14:41Z confirmed the root cause
(`refresh_after == expires_at` -> both required sessions expired at 14:34Z).
Fresh sessions (valid to 20:40Z) were copied, and `musicbot` now runs
`ghcr.io/ozard-02/music_loop:1.2.5`; the first 1.2.5 check is `ok: true`,
next due refresh 18:39Z. 1.2.5 also contains the artist search endpoints.

## Phase 21 — the gateway's 24h session cap (2026-11-29)

The recurring expiry is **not** a refresh bug.  The gateway enforces an
absolute session lifetime of ~24h from creation; refresh only extends by 4h
and is clipped at the cap.  Evidence from `session_status.jsonl`:

- 2026-11-28T14:34Z session created, first expiry 20:34Z.
- Refreshes at 18:40, 22:41, 02:41, 06:41 all added 4h.
- 2026-11-29T10:41Z refresh returned expiry **14:34Z** (not 14:41Z) and
  `refresh_after == expires_at` — the gateway saying "last expiry".
- 2026-11-29T14:34Z both sessions expired, exactly 24h after creation.
- A bootstrap probe with an old known `install_id` returns a Turnstile
  challenge, not a session: there is no browserless renewal past the cap.

1.2.5's 2h lead fixes the earlier "refresh after expiry" failure but cannot
beat the cap.  Current session created 14:40Z on 29/11 caps at 14:40Z on
30/11.  Options under discussion: workstation timer that re-seeds headlessly
and copies the JSONs, a one-shot browser sidecar on the NAS, or long-lived
provider credentials.  Do not re-seed manually without deciding the path.

## Phase 22 — Album-context metadata + tag repair (2026-11-29)

`/fixmetadata`'s Spotify search fallback corrupted fresh Deezer downloads:
search returns the track artists as `album_artist`, position 0 and no total /
date, so `MM Vol. 2` and `MM Vol. 4` split into one Navidrome album per
featured artist with `TRACKNUMBER=1`. The downloads themselves were correct;
the repair pass was not.

- [x] `deezer_meta.py`: pass `artist_names` / `album_artist_names` (commas stay
      inside a name), prefer the album release date over the track date.
- [x] `deezer_meta.py`: `fetch_album_id_for_isrc()` / `fetch_album_tracks()`
      for deterministic album resolution when there is no Spotify URL.
- [x] `scripts/fix_metadata.py`: Spotify URL → track + album hydration; ISRC →
      Deezer album; Deezer URL → track/album; Spotify search only as a last
      resort with album hydration, otherwise skip. ISRC mismatch skips.
- [x] `flac_utils.retag_core_tags()`: rewrite only ALBUM/ALBUMARTIST/
      TRACKNUMBER/TRACKTOTAL/DISCNUMBER/DISCTOTAL/DATE/ISRC in place.
- [x] `downloader._retag_existing()`: album/track jobs repair wrong core tags
      on files that already exist; playlist jobs do not guess.
- [x] Tests: Deezer names/date/ISRC lookup, album hydration, no-bare-search,
      ISRC mismatch, retag-on-skip, comma names. Full suite: 518 passed.
- [x] Repair `MadMan/MM Vol. 2` and `MM Vol. 4` from Deezer album metadata by
      ISRC (title+duration fallback for the re-released "Solo Per Me"); delete
      the duplicate Intro and `Veleno 8 (feat. Gemitaiz)` files + `.lrc`.
      Verified: 10 and 16 tracks, `ALBUMARTIST=MadMan`, positions 1..10/16.
- [x] Navidrome: removed the overlapping `/music` (`Music Library`) row and
      its cascaded media files, kept `Espo02` (`/music/Espo02_Music`); removed
      the two stale missing rows for the deleted duplicates and fixed the two
      album counters. Backup: `navidrome.db.bak-20261129-2217`.

## Phase 23 — Second library cleanup pass (2026-11-29)

Scanned all 2,956 FLACs after Phase 22. The same search-fallback damage and
album-artist inconsistencies remained in seven other albums. Repaired in place
with a one-off manifest (mutagen on the NAS, no audio transcoding):

- [x] Track numbers restored from Deezer album tracklists: `MDMA` (5 tracks),
      `io Individuo`, `PRIMA`, `NOI, LORO, GLI ALTRI`, `CCCP – Ortodossia II`;
      disc numbers restored for `68 (Till The End)`.
- [x] Album consolidation (retag + move to one folder):
      `DOOM`/`HABITAT` → `nayt`;
      `L'Alba` → `La Crème`;
      `Scatola Nera` → `MadMan, Gemitaiz`;
      `Scialla Semper` → 9-track `Massimo Pericolo`;
      `Scialla Semper (Emodrill Repack)` → `Massimo Pericolo, Crookers`.
- [x] Scialla Semper 9-track completed via two Deezer track downloads
      (`Cocco`, `Scialla semper`), queued through the bot worker.
- [x] Tyler, The Creator: merged `Tyler` + `The Creator` into one artist and
      moved 19 files from `Tyler/`; album totals filled.
- [x] Macklemore & Ryan Lewis: deduplicated the repeated artist values and
      moved `The Heist` out of the doubled folder.
- [x] Tagless `Unknown Artist - Unknown.flac` identified from its lyrics as
      “New Walk” by 紫 今; retagged, moved and its `.lrc` header fixed.
- [x] 14 exact duplicates verified (same ISRC/title + duration) and deleted;
      one alternate Scialla version kept under `_extras/`.
- [x] Pruned 18 empty source folders; Navidrome missing rows purged, album
      stats fixed, one library (`Espo02`) left. Backup:
      `navidrome.db.bak-20261129-2246`.
- [x] Removed 36 `.part`/`.enc` leftovers (301.2 MB); no playable files
      touched, no Navidrome rows affected (`Tyler/IGOR` partial folder pruned).
- [ ] Still partial, not re-downloaded: `Scatola Nera` 9/12, `L'Alba` 8/18,
      `Scialla Semper (Emodrill Repack)` 10/13, Tyler albums.
- [ ] Deferred duplicate-edition cleanup: `OBE`, `NOI, LORO, GLI ALTRI (Deluxe)`,
      `Ora (Deluxe Version)`, `Cultura Italiana Pt.2` (alternate versions share
      track numbers; needs edition decisions).
- [ ] 2,466 older FLACs still have no ISRC; low priority (most have Spotify URLs).

### Phase 21 update — 2026-12-01

The cap is confirmed by the logs, including a 1.2.5 regression:

- 2026-11-30T10:57Z refresh returned the capped expiry 14:40Z with
  `refresh_after == expires_at`.
- 1.2.5 kept forcing the refresh because of the 2h lead.  At 12:57Z the
  gateway answered 200 with the same expiry (`refresh did not extend the
  expiry` in the log); at 14:28Z it answered `401 SESSION_INVALID`, and
  SpotiFLAC cleared a session that was still valid, so downloads stopped
  ~12 minutes before the real cap.

Implemented:

- [x] `session_refresh.py` reports `capped` and stops refreshing when
      `refresh_after == expires_at` (the old 2h lead caused the 401).
- [x] The cross-process wrapper in `spotiflac_patch.py` uses the same rule.
- [x] `scripts/seed_sessions.py --force --non-interactive` re-verifies in a
      temp dir with the live `install_id`, then swaps the new file atomically.
- [x] `scripts/session_keeper.py` reads the NAS status hourly and re-seeds
      only when expired / <1h / capped, then copies both JSONs atomically.
- [x] systemd user timer installed on the workstation (`spoty-loop-sessions`).
- [x] Full suite: 525 passed.
- [ ] Tag v1.2.6 and deploy `ghcr.io/ozard-02/music_loop:1.2.6` to TrueNAS.

### Phase 21 follow-up — visible solver window (2026-12-03)

The workstation keeper's Chromium is deliberately non-headless (Cloudflare
rejects headless), but Hyprland clamps the off-screen window onto the leftmost
monitor, so tabs appeared while the timer was seeding.  Fixed with a runtime
Hyprland rule: the solver is launched with `--class=spoty-sessions
--ozone-platform=x11` and `hyprctl eval` moves that class to
`special:spoty`; no config file is edited.  Also fixed the keeper's partial
failure: if one provider's Turnstile fails, the successful provider is still
copied, and only the failed one is retried next time.

- [x] Hidden solver window verified: test Chromium stayed on `special:spoty`.
- [x] Partial seed/copy verified by the 2026-12-03 keeper runs.

## Phase 22 — always-on keeper on cachyos (2026-12-03)

The workstation timer is disabled; the keeper now runs on
`cachyos.netbird.cloud` (up 24 days, Hyprland, linger enabled).

- [x] User-space venv `/home/espo/spoty-keeper/venv` with SpotiFLAC 5.0.6,
      pydoll 3.0.1 and Playwright; Chromium installed to
      `~/.cache/ms-playwright/chromium-1255`.
- [x] Copied the pinned extensions and scripts; both providers seeded
      successfully from cachyos (deezer/qobuz active until 03:42/03:43Z).
- [x] Systemd user timer `spoty-loop-sessions.timer` installed and active;
      first service run read the NAS status and skipped correctly.
- [x] Workstation timer stopped and disabled.
- [ ] Optional: install Xvfb on cachyos so the keeper also works without a
      logged-in Hyprland session.

## Phase 23 — gateway download verification pause (2026-12-06)

The last track (#433, "Feet Don't Fail Me Now") was not downloaded even though
`session_status.json` said both sessions were active.  The gateway returned
`428 VERIFY_REQUIRED` on the download request; SpotiFLAC cleared the session and
a failed in-container Turnstile attempt wrote a 2h15m `.auth-backoff` file.  The
worker retried every ~1 min, escalating the pause, and gave the track up.

Fixed on the keeper side:

- [x] Proactive browser seed every 5h (the gateway demanded download
      verification ~8.5h after the previous seed, well before the 24h cap).
- [x] Read the gateway `.auth-backoff` file from the NAS and seed immediately
      when it is active; clear it after a successful copy.
- [x] Partial seed/copy: one provider's Turnstile failure no longer discards
      the other provider's fresh session.
- [x] Requeued #433 after a fresh seed + backoff clear: 23 MB FLAC + LRC
      downloaded; queue row `done`, `result_ok=1`.

## Phase 24 — worker backoff + Docker autonomy attempt (2026-12-06)

- [x] Worker now parses the gateway's `verification paused ... next try in X`
      and defers the queue item with `queue.defer()` instead of logging the
      track as failed.  A verification pause no longer consumes
      `MAX_TRACK_RETRIES`/`MAX_QUEUE_RETRIES` or triggers the give-up loop.
- [x] Regression tests for pause parsing and `defer()`; suite 530 passed.
- [x] Tried a separate Docker keeper image (Chromium + Xvfb, one-shot, same
      SpotiFLAC volume).  Turnstile failed in-container both hidden and with
      `TS_DEBUG_VISIBLE=1`: Docker cannot pass the gateway challenge.  Do not
      ship a broken keeper image.
- [x] Keep the cachyos real-desktop keeper (proactive 5h + backoff clear).
- [x] Tag/deploy v1.2.7 with the worker fix (NAS running 1.2.7, build 6fe3b0e).

## Phase 25 — reliable and quieter notifications (2026-12-07)

- [x] `notifications.py`: SQLite outbox for failed Telegram sends; retries with
      exponential backoff and survives restarts.
- [x] `telegram_client.send_message` retries transient failures, queues the
      message, and drops only non-retryable API errors.
- [x] Less noise: routine requeues and gateway verification pauses are silent;
      final done/fail, Spotify pauses, session and keeper alerts remain.
- [x] Richer final messages: failed track titles/errors in done/failure
      notifications.
- [x] Keeper publishes `keeper_status.json` (consecutive failures/providers/
      last error); the bot alerts after two consecutive failures.
- [x] Tests: 539 passed.
- [x] Tag/deploy v1.2.8 (NAS running 1.2.8, build 969557b).

## Phase 26 — API profiles + per-request quality (2026-12-13)

- [x] `POST /api/queue` accepts optional `profile` (Navidrome username) and
      `quality`; both validated.
- [x] Queue rows store `profile` and `quality`; dedup is profile-aware.
- [x] Worker prefers the profile folder (`{profile}_Music`), then the Telegram
      user folder; item quality beats the user default.
- [x] `/api/health` advertises `queue.profiles` and `queue.qualities`.
- [x] Tests: API accept/reject/dedup, queue persistence, worker precedence;
      targeted 168 and full 548 passed.

## Phase 27 — shared signed_sessions permissions (2026-12-14)

The TrueNAS app now runs the bot as `apps` (`PUID=568`) / `truenas_admin`
(`PGID=950`) while the cachyos keeper connects as `truenas_admin`. SpotiFLAC's
`SignedSessionClient.__init__` chmods `signed_sessions` to `0700` on every
client construction, so the directory became unreadable/unwritable for the
keeper and session copies failed with `permission denied` (the bot itself kept
refreshing the existing sessions).

- [x] Patch `spotiflac_patch.py` to restore `0770` after SpotiFLAC's chmod;
      session files remain `0600/0660` (no world access).
- [x] Keeper copies session files atomically with mode `0660`, readable and
      writable by the unprivileged container group.
- [x] NAS `signed_sessions` fixed to `0770 apps:truenas_admin` via
      `filesystem.setperm`; tests cover both behaviors (550 passed).
- [x] Tag/deploy v1.2.9 (NAS running 1.2.9, build 0dd4f9e) and update the
      cachyos keeper script; verified the startup refresh keeps the directory
      at `0770` and the keeper can atomically replace files.

## Phase 28 — unprivileged download subprocess crash loop (2026-12-16)

Queue items #438-#440 requeued with exponential backoff and kept crashing.
Root cause: `file_log_path()` returned `None` for the named logger because
`setup_logger` attaches handlers to the root logger, so `download_job.py`
fell back to `/app/spoty_loop.log`.  That worked only while the container ran
as root; under `apps:950` opening `/app/spoty_loop.log` raises
`PermissionError` before logging is configured.

- [x] Worker captures child stderr (tail 8 KiB) and logs it with exit code on
      crash; logs the crash requeue too (v1.2.10, build `bff20d4`).
- [x] `download_job.py` passes the spec log path straight to `setup_logger`,
      so `None` resolves `SPOTIFLAC_DATA_DIR/spoty_loop.log` (v1.2.11, build
      `b72b2c4`).
- [x] Verified permissions: `spotiflac/` and `signed_sessions/` are
      `0770 apps:truenas_admin`, media root `0775 truenas_admin:truenas_admin`;
      keeper probe succeeds and new profile folder is created as
      `esplor02_Music` (`apps:truenas_admin`).
- [x] Retried #438-#440 after deploy: 15 + 8 + 1 tracks downloaded (24 FLAC,
      445 MiB), 0 failed; all three queue rows `done`.

## Phase 29 — add Tidal provider (2026-12-19)

Add Tidal (FLAC lossless) to the download chain before Amazon.  Apple Music
was evaluated and rejected: its extension only delivers ALAC in `.m4a`, which
would require non-FLAC support across naming/tagging/reconcile for little gain.

- [x] Installed `tidal-web` 1.2.22 (same `tidal-web@1.2.5` session appVersion as
      the installed 1.2.17) into the workstation extensions directory.
- [x] Default chain is now `["qobuz", "deezer", "tidal", "amazon"]`
      (`config.py`, `config.default.json`, local config); provider order keeps
      Tidal ahead of Amazon.
- [x] `downloader._client_kwargs()` sets `transcode_to="flac"`: Tidal can serve
      FLAC-in-MP4 (`.m4a`), while naming/tagging/reconcile expect `.flac`.
      SpotiFLAC skips transcoding when the file is already FLAC.
- [x] `worker._session_extension_names()` maps `tidal → tidal-web` and requires
      every configured provider's session, not just the first two.
- [x] `scripts/session_keeper.py` now requires/reseeds `qobuz-web`, `deezer`,
      `tidal-web`, `amazon` (Amazon was previously omitted); seed timeout and
      systemd `TimeoutStartSec` raised 300/360s → 900s for four challenges.
- [x] `scripts/seed_sessions.py` defaults updated; tests cover provider list,
      alias mapping, required sessions, and FLAC transcode option.
- [x] Full suite green (554 passed).
- [x] Tidal extension 1.2.22 copied to cachyos keeper and NAS extensions;
      keeper scripts + systemd timeout updated on cachyos; NAS `services` set to
      `["qobuz","deezer","tidal","amazon"]`.
- [x] Seeded tidal-web and amazon on cachyos; both session files copied to NAS
      (active until ~00:07Z), gateway backup cleared.
- [x] Tagged and pushed `v1.2.12` (`e1e80c8`); CI test + image build green;
      GHCR tags `1.2.12`, `1.2`, `latest` present.
- [x] Updated TrueNAS app `musicbot` image to `ghcr.io/ozard-02/music_loop:1.2.12`
      via `midclt app.update` (only image values changed); verified RUNNING,
      `/api/health` ok with build `e1e80c8`, clean startup, and
      `session_status.json` shows all four sessions active.

## Phase 30 — keeper auth-backoff handling (2026-12-20)

At 09:56Z the gateway returned `VERIFY_REQUIRED` ~3.5h after the last
proactive seed, clearing the three older sessions and leaving #455 paused.
The hourly keeper re-seeded at 09:17Z and sessions were active again by
09:36Z, but downloads stayed paused because the gateway `.auth-backoff`
file was never actually cleared.

- [x] Root cause: `_nas_backoff_remaining` and `_clear_backoff` passed
      `["ssh", nas, "sh", "-c", script]`; OpenSSH joins argv with spaces, so
      the remote ran `sh -c for` / `sh -c rm` and silently did nothing.
      Both now send one properly formed remote command string.
- [x] `_clear_backoff` logs remote failures instead of silently ignoring them.
- [x] Proactive seed interval reduced 5h → 3h (gateway demanded verification
      after ~3.5h on 2026-12-20); docs updated.
- [x] Tests for remote backoff parsing and clear command; updated keeper
      deployed to cachyos; stale NAS backoff file cleared.



## Phase 31 — recovery latency hardening (2026-12-20)

- [x] Keeper backoff read/clear uses remote `find` instead of shell globs
      (works under TrueNAS zsh when no backoff file exists).
- [x] Keeper systemd timer checks every 15 minutes (was hourly); docs updated.
- [x] Queue `defer()` marks rows `deferred=1`; `QueueManager.release_deferred()`
      clears only gateway-verification deferrals.  Worker session refresh
      releases them and wakes the worker, without touching failure backoffs.
- [x] Tests: queue release semantics + worker refresh hook; full suite green.
- [x] Cachyos keeper script + timer updated (daemon-reload done, 15m cadence).
- [x] Released and deployed v1.2.13 (`157d6ed`); TrueNAS `musicbot` RUNNING on
      `ghcr.io/ozard-02/music_loop:1.2.13`, `/api/health` ok with build
      `157d6ed`, all four sessions active after restart; full suite 558 passed.

## Phase 32 — file-command library folder (2026-12-20)

Telegram downloads land in the caller's `{username}_Music` folder, while the
main Navidrome/Laila library is the profile folder `esplor02_Music`.  File
commands were confined to the Telegram folder, so they never touched the main
library.

- [x] `config.py` reads optional `commandsFolder` (single safe folder name,
      invalid values logged and ignored) and exposes `commands_folder`.
- [x] `bot.py` `_commands_cfg()` picks `commands_folder` when set, else the
      caller's Telegram folder; used by `/mkplaylist`, `/fixmetadata`,
      `/synclyrics`, `/rmplaylist`.  Downloads/search queueing unchanged.
- [x] Escape checks stay relative to the selected library; full suite green.
- [x] Added `"commandsFolder": "esplor02_Music"` to NAS and local config.json.
- [x] Released and deployed v1.2.14 (`b457558`); TrueNAS `musicbot` RUNNING on
      `ghcr.io/ozard-02/music_loop:1.2.14`, `/api/health` ok, build `b457558`,
      all four sessions active; full suite 568 passed.

## Phase 33 — Deezer-first tag enrichment (2026-12-20)

Apple-first enrichment (`apple, deezer, soundcloud`) was overriding metadata on
Deezer/Laila downloads; user prefers Deezer values.

- [x] Shared `ENRICH_PROVIDERS = ["deezer", "apple", "soundcloud"]` in
      `config.py`; `downloader._client_kwargs()` and `scripts/fix_metadata.py`
      use it for downloads and `/fixmetadata`.
- [x] Docs/comments updated; tests expect Deezer-first; full suite green.
- [x] Released and deployed v1.2.15 (`c0dca58`); TrueNAS `musicbot` RUNNING on
      `ghcr.io/ozard-02/music_loop:1.2.15`, `/api/health` ok, build `c0dca58`,
      all four sessions active; full suite 568 passed.

## Phase 34 — metadata consistency hardening (2026-12-21)

Implemented the six follow-up improvements after the artist-folder cleanup:

- [x] `album_meta.py`: Spotify-link/search downloads are hydrated from Deezer
      album metadata (ISRC/title/artist scoring, latest matching edition,
      fallback to original Spotify metadata); `downloader.run_url` downloads
      hydrated tracks through the SpotiFLAC worker path.
- [x] `scripts/fix_metadata.py`: album-level canonical Deezer identity per
      folder, canonical tags + one cover per album, full artist/album path
      moves within the library root, `.lrc` sidecars, duplicate ISRCs moved to
      `~/.spotiflac/backups/`, dry-run default preserved.
- [x] `track_utils.resolve_existing_child()` reuses existing case/punctuation
      equivalent artist/album folders; source empty parents pruned on rename.
- [x] Download cover resolution cached per album key (`_fix_cover`) so tracks
      in one album share identical cover bytes.
- [x] New read-only `scripts/audit_library.py` + `/audit` Telegram command and
      `download_job.py` command type.
- [x] Tests: album hydration, canonical fixmetadata move/dedupe/cover, folder
      reuse, audit detection, bot audit; full suite 579 passed.
- [x] Released/deployed v1.2.16 (`a6d77bb`); TrueNAS `musicbot` RUNNING on
      `ghcr.io/ozard-02/music_loop:1.2.16`, `/api/health` ok, build `a6d77bb`,
      all four sessions active; full suite 579 passed.


## Phase 35 — risk-gated keeper alerts (2026-12-22)

Intermittent Turnstile failures on different providers during proactive seeds
(tidal-web at 16:32Z, amazon at 19:48Z) left every required session active for
hours, yet the keeper counted both as consecutive failures and the bot sent a
false "Session keeper is failing" alert.

- [x] `scripts/session_keeper.py` counts a failed provider only when its
      existing NAS session is missing/expired/capped/within 1h; benign partial
      seeds reset the failure state, and a healthy NAS check clears stale
      failure counters.
- [x] `worker.keeper_alert()` cross-checks `session_status.json` and suppresses
      alerts while every required session is active with >1h left.
- [x] Tests for benign vs risky partial seeds, stale-state reset, and bot
      alert suppression; full suite green (589 passed).
- [x] Tag/deploy v1.2.17 (`5efc04b`); updated cachyos keeper script; manual
      healthy run cleared stale `keeper_status.json` to 0; TrueNAS `musicbot`
      RUNNING on `ghcr.io/ozard-02/music_loop:1.2.17`, `/api/health` ok with
      build `5efc04b`, all four sessions active.
