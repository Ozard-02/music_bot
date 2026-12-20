"""Core download engine: run_url() handles tracks, albums, playlists.

Runs inside the download subprocess (download_job.py) — never imported by the
parent. Cross-job overlap protection uses flock lockfiles because each job is
its own process.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from album_meta import hydrate_tracks_from_deezer
from config import (
    ENRICH_PROVIDERS,
    MAX_CONCURRENT,
    PER_TRACK_TIMEOUT,
    PER_TRACK_RETRIES,
    SPOTIFY_BLOCKED_ERROR,
)

# Import the patch before anything that imports SpotiFLAC: it skips the GitHub
# version check and installs the console/MusicBrainz patches at import time.
import spotiflac_patch  # noqa: F401

from deezer_meta import (
    DeezerMetadataError,
    fetch_tracks as fetch_deezer_tracks,
    parse_deezer_url,
)
from flac_utils import (
    embed_cover,
    get_track_id_from_file,
    read_lrc,
    resolve_cover_data,
    retag_core_tags,
    write_lrc_sidecar,
)
from track_utils import (
    on_disk_relative_path,
    partition_tracks,
    prune_empty_parents,
    spotiflac_track_relative_path,
    track_relative_path,
)


@dataclass(frozen=True)
class DownloadResult:
    """Typed outcome of a download job (tracks/albums/playlists)."""

    ok: int = 0
    skipped: int = 0
    failed: int = 0
    failed_tracks: list[tuple] = field(default_factory=list)
    gave_up_tracks: list[tuple] = field(default_factory=list)
    total: int = 0
    providers: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


_SPOTIFY_BLOCK_RE = re.compile(r"\b(406|429)\b")


def is_spotify_block(exc: BaseException) -> bool:
    """True when Spotify refused us with 406/429 (IP rate-limit/block).

    SpotiFLAC lets httpx.HTTPStatusError through unchanged, e.g.
    "Client error '406 Not Acceptable' for url 'https://open.spotify.com'"."""
    text = str(exc)
    return "spotify.com" in text and bool(_SPOTIFY_BLOCK_RE.search(text))


def _client_kwargs(cfg: dict) -> dict:
    """SpotiFLAC options shared by the Spotify and Deezer paths."""
    return {
        "output_dir": cfg["output_dir"],
        "services": cfg["services"],
        "quality": cfg["quality"],
        "filename_format": cfg["filename_format"],
        "use_artist_subfolders": cfg["use_artist_subfolders"],
        "use_album_subfolders": cfg["use_album_subfolders"],
        "first_artist_only": cfg["first_artist_only"],
        "embed_lyrics": cfg["embed_lyrics"],
        "lyrics_providers": cfg.get("lyrics_providers") or None,
        "enrich_providers": list(ENRICH_PROVIDERS),
        "track_max_retries": PER_TRACK_RETRIES,
        "timeout_s": PER_TRACK_TIMEOUT,
        "max_concurrent_downloads": MAX_CONCURRENT,
        # SpotiFLAC 5.x defaults to True; keep the 1.x tagging behaviour.
        "include_featuring": False,
        # Tidal can deliver lossless FLAC inside an .m4a (DASH/MP4) container;
        # the naming, tagging and reconcile code here expects .flac.  SpotiFLAC
        # skips this when the provider already returned FLAC.
        "transcode_to": "flac",
        # Pin the installed extensions: the signed session is keyed by the
        # manifest's appVersion, so an automatic extension update can orphan
        # it. Updates are explicit (copy extensions + re-seed when needed).
        "sync_extensions": False,
    }


async def run_url(
    url: str,
    cfg: dict,
    logger: logging.Logger,
    skip_titles: set[str] | None = None,
    progress_cb=None,
    failure_cb=None,
) -> DownloadResult:
    from SpotiFLAC import AsyncSpotiFLAC
    from SpotiFLAC.core.spotify_metadata import parse_spotify_url

    parsed = parse_spotify_url(url)

    async with AsyncSpotiFLAC(**_client_kwargs(cfg)) as client:
        if parsed["type"] == "track":
            try:
                track = await client.get_track_metadata(url)
                if track is None:
                    raise TypeError("get_track_metadata returned None")
                tracks = [track]
            except Exception as exc:
                logger.exception("Track metadata failed for %s", url)
                err = SPOTIFY_BLOCKED_ERROR if is_spotify_block(exc) else "metadata_error"
                if failure_cb:
                    failure_cb("", url, err)
                return DownloadResult(failed=1, failed_tracks=[("", url, err)], total=1)
        else:
            _, tracks = await client.get_playlist(url)
        original = list(tracks)
        try:
            tracks = await hydrate_tracks_from_deezer(tracks)
        except Exception as exc:  # noqa: BLE001 - hydration must never block downloads
            logger.debug("Deezer album hydration skipped: %s", exc)
            tracks = original
        download_one = None
        if any(new is not old for new, old in zip(tracks, original)):
            # Deezer metadata matched: download using those canonical tracks
            # instead of letting SpotiFLAC re-resolve the Spotify URL.
            download_one = lambda track: _download_metadata(
                client, track, is_album=parsed["type"] == "album"
            )
        return await _download_tracks(
            client,
            tracks,
            cfg,
            logger,
            skip_titles,
            progress_cb,
            failure_cb,
            download_one=download_one,
            retag_existing=parsed["type"] in ("track", "album"),
        )


async def _download_metadata(client, track, *, is_album: bool = False):
    """Download one already-resolved TrackMetadata through SpotiFLAC.

    `AsyncSpotiFLAC.download_track()` always re-resolves metadata from a
    Spotify URL. For Deezer we already have the metadata, so go one level
    down to the downloader's worker, which still runs the normal provider
    chain, retries and per-track timeout.

    `collection_name` must stay empty and `is_playlist` false: SpotiFLAC
    prepends the collection name to the output directory when either is set,
    which would put playlist tracks under an unwanted `Deezer/` folder.
    """
    downloader = getattr(client, "_downloader", None)
    worker = getattr(downloader, "_run_worker_async", None)
    if worker is None:
        raise RuntimeError("SpotiFLAC downloader is unavailable")
    return await worker(
        [track],
        "",
        {},
        is_album,
        False,
    )


async def run_deezer(
    url: str,
    cfg: dict,
    logger: logging.Logger,
    skip_titles: set[str] | None = None,
    progress_cb=None,
    failure_cb=None,
) -> DownloadResult:
    """Download a Deezer track/album/playlist using Deezer metadata."""
    from SpotiFLAC import AsyncSpotiFLAC

    parsed = parse_deezer_url(url)
    if parsed is None:
        err = "invalid_deezer_url"
        if failure_cb:
            failure_cb("", url, err)
        return DownloadResult(failed=1, failed_tracks=[("", url, err)], total=1)

    try:
        tracks = await fetch_deezer_tracks(url)
    except DeezerMetadataError as exc:
        logger.exception("Deezer metadata failed for %s", url)
        if failure_cb:
            failure_cb("", url, "metadata_error")
        return DownloadResult(failed=1, failed_tracks=[("", url, "metadata_error")], total=1)
    except Exception as exc:  # noqa: BLE001 - job must return a result
        logger.exception("Unexpected Deezer metadata failure for %s", url)
        if failure_cb:
            failure_cb("", url, "metadata_error")
        return DownloadResult(failed=1, failed_tracks=[("", url, str(exc))], total=1)

    if not tracks:
        if failure_cb:
            failure_cb("", url, "metadata_error")
        return DownloadResult(failed=1, failed_tracks=[("", url, "metadata_error")], total=1)

    is_album = parsed["type"] == "album"
    async with AsyncSpotiFLAC(**_client_kwargs(cfg)) as client:
        return await _download_tracks(
            client,
            tracks,
            cfg,
            logger,
            skip_titles,
            progress_cb,
            failure_cb,
            download_one=lambda track: _download_metadata(
                client,
                track,
                is_album=is_album,
            ),
            retag_existing=parsed["type"] in ("track", "album"),
        )


async def _fix_cover(track, cfg: dict, logger: logging.Logger) -> None:
    rel = on_disk_relative_path(track, cfg)
    if not rel:
        return
    fpath = Path(cfg["output_dir"]) / rel

    try:
        cache = cfg.setdefault("_album_cover_cache", {})
        key = (
            str(getattr(track, "album_artist", "") or ""),
            str(getattr(track, "album", "") or ""),
            str(getattr(track, "cover_url", "") or ""),
        )
        if key in cache:
            data = cache[key]
        else:
            data = await resolve_cover_data(track)
            cache[key] = data
        if data is None:
            return
        await asyncio.to_thread(embed_cover, fpath, data)
        logger.debug("Cover overwritten for %s", rel)
    except Exception:
        logger.debug("Cover overwrite failed for %s", rel)


def _write_lyrics_sidecar(track, cfg: dict, logger: logging.Logger) -> None:
    """Write a .lrc sidecar from lyrics already embedded by SpotiFLAC."""
    rel = on_disk_relative_path(track, cfg)
    if not rel:
        return
    fpath = Path(cfg["output_dir"]) / rel
    try:
        lrc = read_lrc(fpath)
        if lrc:
            write_lrc_sidecar(fpath, lrc)
            logger.debug("Lyrics sidecar written for %s", rel)
    except Exception:
        logger.debug("Lyrics sidecar failed for %s", rel)


async def _normalize_tags(track, cfg: dict, logger: logging.Logger) -> None:
    """Align the core tags with the resolved album metadata.

    SpotiFLAC's tagger writes DATE as the four-digit year and can keep a
    track-level artist list; this second pass writes the album's full date and
    the real album artist (comma names stay whole) without touching lyrics or
    cover art.
    """
    rel = on_disk_relative_path(track, cfg)
    if not rel:
        return
    try:
        await asyncio.to_thread(
            retag_core_tags, Path(cfg["output_dir"]) / rel, track
        )
    except Exception:
        logger.debug("Could not normalize tags for %s", rel)


# Cross-process in-flight guard: each job is its own process, so process-local
# state can't coordinate. A flock lockfile per track id (LOCK_EX|LOCK_NB) under
# <output_dir>/.inflight/<id>.lock does. flock releases automatically on
# process exit — no stale locks, no cleanup needed.


def _inflight_lockfile(track_id: str, cfg: dict) -> Path:
    d = Path(cfg["output_dir"]) / ".inflight"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{track_id}.lock"


def _try_lock_track(track_id: str, cfg: dict) -> object | None:
    """Return an open locked fd, or None if another job holds the lock."""
    import fcntl

    fd = os.open(_inflight_lockfile(track_id, cfg), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise
    return fd


def _rename_after_download(track, cfg: dict, logger: logging.Logger, started: float | None = None):
    """Normalize a freshly downloaded file from SpotiFLAC's naming to ours."""
    spoti_rel = spotiflac_track_relative_path(track, cfg)
    orig_rel = track_relative_path(track, cfg)
    if spoti_rel == orig_rel:
        return
    spoti_path = Path(cfg["output_dir"]) / spoti_rel
    orig_path = Path(cfg["output_dir"]) / orig_rel
    if not spoti_path.exists():
        return
    try:
        if started is None or spoti_path.stat().st_mtime < started:
            logger.warning(
                "Not renaming %s — file pre-dates this download",
                spoti_rel,
            )
            return
        if orig_path.exists():
            if (
                get_track_id_from_file(spoti_path) == track.id
                and get_track_id_from_file(orig_path) == track.id
            ):
                logger.warning("Target exists, removing duplicate: %s", spoti_path)
                spoti_path.unlink()
                return
            logger.warning(
                "Target exists but ID mismatch, keeping both: %s (skip unlink)",
                spoti_path,
            )
            return
        orig_path.parent.mkdir(parents=True, exist_ok=True)
        spoti_path.rename(orig_path)
        logger.info("Renamed %s -> %s", spoti_rel, orig_rel)
        # Remove only now-empty source parents (rmdir fails if a concurrent
        # download still uses them, so this is safe under parallelism).
        prune_empty_parents(spoti_path, Path(cfg["output_dir"]))
    except Exception as exc:
        logger.warning("Rename %s -> %s failed: %s", spoti_rel, orig_rel, exc)


def _last_result(client, track_id: str):
    """Best-effort per-track DownloadResult from SpotiFLAC 5.x.

    The engine keeps the last batch in ``_last_results``; concurrent downloads
    share it, so this is only a hint for the provider name and error text —
    never the source of truth for whether a file was written.
    """
    results = getattr(getattr(client, "_downloader", None), "_last_results", None)
    if isinstance(results, dict):
        return results.get(track_id)
    return None


async def _retag_existing(tracks: list, cfg: dict, logger: logging.Logger) -> int:
    """Correct album-level tags on files that were already on disk.

    A file existing at the expected path used to mean "nothing to do", even
    when its ALBUMARTIST/TRACKNUMBER were wrong (the /fixmetadata search
    fallback wrote those). Re-adding the album now repairs them in place.
    """
    if not tracks:
        return 0
    root = Path(cfg["output_dir"])
    retagged = 0
    for track in tracks:
        rel = on_disk_relative_path(track, cfg)
        if not rel:
            continue
        lock_fd = _try_lock_track(track.id, cfg)
        if lock_fd is None:
            continue  # another job is writing this track right now
        try:
            if await asyncio.to_thread(retag_core_tags, root / rel, track):
                retagged += 1
                logger.info("Retagged existing file: %s", rel)
        except Exception:
            logger.debug("Could not retag existing file: %s", rel)
        finally:
            try:
                os.close(lock_fd)
            except OSError:
                pass
    if retagged:
        logger.info(
            "Retagged %d existing track(s) with the album's metadata", retagged
        )
    return retagged


async def _download_tracks(
    client,
    tracks: list,
    cfg: dict,
    logger: logging.Logger,
    skip_titles: set[str] | None = None,
    progress_cb=None,
    failure_cb=None,
    download_one=None,
    retag_existing: bool = False,
) -> DownloadResult:
    existing, given_up, missing = partition_tracks(tracks, cfg, skip_titles)
    total = len(existing) + len(given_up) + len(missing)
    existing_count = len(existing)
    given_up_count = len(given_up)
    logger.info(
        "Pre-check: %d/%d tracks exist on disk (%d new, %d given up)",
        existing_count, total, len(missing), given_up_count,
    )
    if retag_existing and existing:
        await _retag_existing(existing, cfg, logger)

    if not missing:
        logger.info("All %d tracks already on disk — nothing to do", total)
        return DownloadResult(
            skipped=existing_count,
            gave_up_tracks=[(t.id, t.title, "gave_up") for t in given_up],
            total=total,
        )

    sem = asyncio.Semaphore(MAX_CONCURRENT)
    failed_list = []
    skipped_inflight = []
    done_count = 0
    providers: dict[str, int] = {}

    async def _dl(track):
        nonlocal done_count
        async with sem:
            # _try_lock_track is synchronous and has no await inside, so the
            # event loop cannot interleave another track between open+flock.
            lock_fd = _try_lock_track(track.id, cfg)
            if lock_fd is None:
                skipped_inflight.append(track)
                return
            failed_here = False
            try:
                started = time.time()
                if download_one is not None:
                    fl = await download_one(track)
                else:
                    fl = await client.download_track(track.external_url)
                if fl:
                    failed_here = True
                    failed_list.append(track)
                    if failure_cb:
                        for f in fl:
                            if isinstance(f, tuple):
                                title, err = f[1], f[3] or "download_failed"
                            else:
                                title = f.title
                                result = _last_result(client, track.id)
                                err = getattr(result, "error", None) or "download_failed"
                            failure_cb(track.id, title, err)
                else:
                    await asyncio.to_thread(_rename_after_download, track, cfg, logger, started)
                    await _normalize_tags(track, cfg, logger)
                    await _fix_cover(track, cfg, logger)
                    if cfg.get("embed_lyrics"):
                        await asyncio.to_thread(_write_lyrics_sidecar, track, cfg, logger)
            except Exception as exc:
                failed_here = True
                failed_list.append(track)
                if failure_cb:
                    failure_cb(track.id, track.title, str(exc))
            finally:
                if lock_fd is not None:
                    try:
                        os.close(lock_fd)  # releases flock
                    except OSError:
                        pass
            done_count += 1
            provider = None
            if not failed_here:
                result = _last_result(client, track.id)
                provider = getattr(result, "provider", None)
                if provider:
                    providers[provider] = providers.get(provider, 0) + 1
            if progress_cb:
                # Called inline (cheap: one stdout line in the job process)
                # so every protocol write stays on the event-loop thread.
                progress_cb(done_count, len(missing), track.title, provider)

    await asyncio.gather(*[_dl(t) for t in missing], return_exceptions=True)

    # Reconcile: a track counts as ok only if a file actually exists on disk
    failed_ids = {t.id for t in failed_list}
    skip_ids = {t.id for t in skipped_inflight}
    base = Path(cfg["output_dir"])
    for t in missing:
        if t.id in failed_ids or t.id in skip_ids:
            continue
        if not (base / track_relative_path(t, cfg)).exists() and not (
            base / spotiflac_track_relative_path(t, cfg)
        ).exists():
            failed_list.append(t)
            failed_ids.add(t.id)
            logger.warning("Reconcile: no file on disk after download: %s", t.title)
            if failure_cb:
                failure_cb(t.id, t.title, "no_file_after_download")

    failed = len(failed_list)
    ok = len(missing) - failed - len(skipped_inflight)
    skipped = existing_count + len(skipped_inflight)
    if skipped_inflight:
        logger.info("Skipped %d track(s) already in flight in another job", len(skipped_inflight))
    logger.info("PASS — %d ok, %d skipped, %d failed", ok, skipped, failed)
    return DownloadResult(
        ok=ok,
        skipped=skipped,
        failed=failed,
        failed_tracks=[(t.id, t.title, "download_failed") for t in failed_list],
        gave_up_tracks=[(t.id, t.title, "gave_up") for t in given_up],
        total=total,
        providers=providers,
    )