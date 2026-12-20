#!/usr/bin/env python3
"""Re-tag FLAC files with album context.

Fixes the "one album name split into multiple Navidrome albums" problem:
re-embedding through SpotiFLAC deletes the old tags, strips every
MUSICBRAINZ_* ID (which came from Qobuz enrichment and were often bogus)
and writes clean metadata with Deezer-first enrichment.

Album-level fields always come from the album, never from a single track:
a Spotify URL is hydrated through the album endpoint, a fresh Deezer file is
resolved by ISRC + Deezer album detail, and Spotify search is only a last
resort that must yield an album context or the file is skipped. Files whose
real album differs from the folder they sit in are moved into the folder of
their real album. Nothing is ever deleted.

Examples:
    python scripts/fix_metadata.py Albums/MADAME --dry-run
    python scripts/fix_metadata.py Albums/MADAME --apply
    python scripts/fix_metadata.py Albums/MADAME --apply --lyrics   # also fetch lyrics
    python scripts/fix_metadata.py /mnt/server/files/Albums --apply   # whole library
"""

import argparse
import asyncio
import logging
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mutagen.flac import FLAC

from album_meta import resolve_canonical_album
from config import (
    ENRICH_PROVIDERS,
    SCRIPT_MAX_CONCURRENT as MAX_CONCURRENT,
    data_dir,
    load_config,
    silence_spotiflac_loggers,
)
from deezer_meta import (
    fetch_album_id_for_isrc,
    fetch_album_tracks,
    fetch_tracks as fetch_deezer_tracks,
    is_deezer_url,
)
from flac_utils import (
    embed_cover,
    get_spotify_id_from_file,
    read_lrc,
    resolve_cover_data,
    retag_core_tags,
    write_lrc_sidecar,
)
from resolver_match import best_track_match
from spotiflac_patch import reset_progress_manager
from track_utils import (
    prune_empty_parents,
    resolve_existing_child,
    sanitize,
)

log = logging.getLogger("fix_metadata")


# Aggregate result lists are only used for CLI/human output; counts stay
# exact. Cap them so a whole-library rescan cannot build an unbounded payload.
_MAX_AGG_LIST = 10_000


def _guess_metadata(filepath: str | Path) -> tuple[str, str] | None:
    """Guess (artist, title) from a '<Artist> - <Title>.flac' filename."""
    name = Path(filepath).stem
    if " - " in name:
        artist, _, title = name.partition(" - ")
        if artist.strip() and title.strip():
            return artist.strip(), title.strip()
    return None


def _read_existing(filepath: str | Path) -> dict[str, str]:
    try:
        audio = FLAC(str(filepath))
        return {
            "album": (audio.get("ALBUM", [""])[0] or "").strip(),
            "albumartist": (audio.get("ALBUMARTIST", [""])[0] or "").strip(),
        }
    except Exception:
        return {"album": "", "albumartist": ""}


def _read_tag(filepath: str | Path, tag: str) -> str:
    try:
        audio = FLAC(str(filepath))
        return (audio.get(tag, [""])[0] or "").strip()
    except Exception:
        return ""


def _norm_title(value: str) -> str:
    return " ".join((value or "").casefold().split())


async def _album_tracks_cached(spotify, album_id: str, cache: dict) -> list:
    key = ("spotify", album_id)
    if key not in cache:
        try:
            _, tracks = await spotify.get_album_tracks_async(album_id)
        except Exception as exc:
            log.debug("Spotify album fetch failed for %s: %s", album_id, exc)
            tracks = []
        cache[key] = tracks
    return cache[key]


async def _hydrate_album(spotify, track, cache: dict):
    """Take album artist/position/totals/date from the album, not the track.

    Spotify search results (and getTrack) carry the *track* artists in
    album_artist and no album total/date. Writing those over a file is what
    split "MM Vol. 4" into one album per featured artist. The album endpoint
    has the right values; if it cannot be fetched, leave the track alone and
    let the caller skip it rather than guess.
    """
    if not track:
        return track
    album_id = str(getattr(track, "album_id", "") or "")
    if not album_id:
        return track

    tracks = await _album_tracks_cached(spotify, album_id, cache)
    if not tracks:
        return track

    match = next((t for t in tracks if t.id == track.id), None)
    if match is None:
        title = _norm_title(getattr(track, "title", ""))
        duration = int(getattr(track, "duration_ms", 0) or 0)
        for candidate in tracks:
            if _norm_title(candidate.title) != title:
                continue
            candidate_duration = int(getattr(candidate, "duration_ms", 0) or 0)
            if duration and candidate_duration and abs(candidate_duration - duration) > 2000:
                continue
            match = candidate
            break
    if match is None:
        return track

    total_discs = max(
        (int(getattr(t, "disc_number", 1) or 1) for t in tracks),
        default=int(getattr(match, "total_discs", 1) or 1),
    )
    return track.model_copy(update={
        "album": match.album or track.album,
        "album_artist": match.album_artist or track.album_artist,
        "album_artist_names": match.album_artist_names or track.album_artist_names,
        "album_id": match.album_id or track.album_id,
        "album_url": match.album_url or track.album_url,
        "track_number": match.track_number or track.track_number,
        "disc_number": match.disc_number or track.disc_number,
        "total_tracks": match.total_tracks or track.total_tracks,
        "total_discs": total_discs,
        "release_date": match.release_date or track.release_date,
        "cover_url": match.cover_url or track.cover_url,
        "copyright": match.copyright or track.copyright,
    })


async def _resolve_deezer(isrc: str, cache: dict):
    """Resolve an ISRC to a full Deezer album track (correct album artist)."""
    isrc = (isrc or "").strip().upper()
    if not isrc:
        return None

    album_key = ("deezer-album", isrc)
    if album_key not in cache:
        try:
            cache[album_key] = await fetch_album_id_for_isrc(isrc) or ""
        except Exception as exc:
            log.debug("Deezer ISRC lookup failed for %s: %s", isrc, exc)
            cache[album_key] = ""
    album_id = cache[album_key]
    if not album_id:
        return None

    tracks_key = ("deezer-tracks", album_id)
    if tracks_key not in cache:
        try:
            cache[tracks_key] = await fetch_album_tracks(album_id)
        except Exception as exc:
            log.debug("Deezer album fetch failed for %s: %s", album_id, exc)
            cache[tracks_key] = []
    return next(
        (t for t in cache[tracks_key] if (t.isrc or "").upper() == isrc),
        None,
    )


def _read_lyrics(filepath: str | Path) -> str:
    try:
        audio = FLAC(str(filepath))
        for tag in ("LYRICS", "UNSYNCEDLYRICS"):
            val = audio.get(tag, [""])[0] if audio.get(tag) else ""
            if val and val.strip():
                return val
    except Exception:
        pass
    return ""


def _write_lyrics(filepath: str | Path, text: str) -> None:
    if not text or not text.strip():
        return
    audio = FLAC(str(filepath))
    audio["LYRICS"] = text
    audio.save()


def _majority(values: list[str]) -> str:
    counts: dict[str, int] = {}
    for v in values:
        if v:
            counts[v] = counts.get(v, 0) + 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _is_foreign(track, folder: Path, majority_album: str) -> bool:
    """True if the track's real album doesn't belong to this album folder."""
    album = (getattr(track, "album", "") or "").strip().lower()
    if not album:
        return False

    candidates = {folder.name.lower()}
    if " - " in folder.name:
        candidates.add(folder.name.split(" - ", 1)[1].strip().lower())
    if album in candidates:
        return False
    if majority_album and album == majority_album.strip().lower():
        return False
    return True


def _move_file(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    n = 1
    while dest.exists():
        dest = dest_dir / f"{src.stem} ({n}){src.suffix}"
        n += 1
    # os.rename fails if a target appeared after the dedup loop (instead of
    # os.replace silently overwriting it) — data-loss guard, see deletion audit.
    os.rename(src, dest)
    return dest


async def _canonical_album_for_tags(
    isrcs: list[str],
    album_title: str,
    album_artist: str,
    cache: dict,
):
    """Resolve one Deezer album for the whole folder (when tags identify it)."""
    if not album_title or not album_artist:
        return None
    key = ("canonical-album", album_title.casefold(), album_artist.casefold())
    if key in cache:
        return cache[key]
    try:
        found = await resolve_canonical_album(
            isrcs, album_title, album_artist, timeout=12
        )
    except Exception as exc:  # noqa: BLE001 - fallback to per-file path
        log.debug("Canonical Deezer album lookup failed for %s: %s", album_title, exc)
        found = None
    cache[key] = found
    return found


def _canonical_target_path(track, cfg: dict, library_root: Path) -> Path:
    first_artist_only = bool(cfg.get("first_artist_only", True))
    artist = sanitize(track.first_artist if first_artist_only else track.artists)
    album_artist = sanitize(track.album_artist)
    album = sanitize(track.album)
    title = sanitize(track.title)
    filename = cfg.get("filename_format", "{artist} - {title}").format(
        artist=artist, title=title
    )
    artist_dir = resolve_existing_child(library_root, album_artist)
    album_dir = resolve_existing_child(library_root / artist_dir, album)
    return library_root / artist_dir / album_dir / f"{filename}.flac"


def _backup_file(path: Path, library_root: Path, backup_root: Path) -> Path:
    try:
        rel = path.relative_to(library_root)
    except ValueError:
        rel = Path(path.name)
    dest = backup_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}.{int(time.time())}{dest.suffix}")
    shutil.move(str(path), str(dest))
    lrc = path.with_suffix(".lrc")
    if lrc.is_file():
        lrc_dest = dest.with_suffix(".lrc")
        if lrc_dest.exists():
            lrc_dest = lrc_dest.with_name(f"{lrc_dest.stem}.{int(time.time())}{lrc_dest.suffix}")
        shutil.move(str(lrc), str(lrc_dest))
    return dest


def _prune_after_backup(path: Path, library_root: Path) -> None:
    prune_empty_parents(path, library_root)


def _move_with_lrc(src: Path, dest: Path, library_root: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(str(dest))
    os.rename(src, dest)
    src_lrc = src.with_suffix(".lrc")
    dest_lrc = dest.with_suffix(".lrc")
    if src_lrc.is_file() and src_lrc != dest_lrc and not dest_lrc.exists():
        try:
            os.rename(src_lrc, dest_lrc)
        except OSError:
            shutil.move(str(src_lrc), str(dest_lrc))
    prune_empty_parents(src, library_root)
    return dest


async def _fix_canonical_folder(
    folder: Path,
    flacs: list[Path],
    found,
    *,
    apply: bool,
    cfg: dict | None,
    library_root: Path,
    backup_root: Path | None,
    progress,
    logger: logging.Logger,
    lyrics: bool,
    lyrics_providers: list[str] | None,
    cache: dict,
) -> dict:
    """Apply one Deezer album identity/cover to every matched FLAC and move
    files to the canonical artist/album path inside the library root."""
    from SpotiFLAC.core.tagger import EmbedOptions, embed_metadata_async

    llog = logger
    _album, tracks = found
    by_isrc = {
        str(getattr(t, "isrc", "") or "").upper(): t
        for t in tracks
        if getattr(t, "isrc", "")
    }
    cfg = cfg or {
        "output_dir": str(library_root),
        "filename_format": "{artist} - {title}",
        "first_artist_only": True,
    }
    res = {
        "total": len(flacs), "fixed": 0, "moved": 0, "deduped": 0,
        "failed": 0, "skipped": 0, "would_fix": 0,
        "details": [], "moved_files": [], "failed_files": [],
    }
    cover_data = None
    if tracks:
        try:
            cover_data = await resolve_cover_data(tracks[0])
        except Exception:
            cover_data = None
    seen_isrc: set[str] = set()
    move_lock = asyncio.Lock()

    async def process(fpath: Path) -> None:
        try:
            isrc = _read_tag(fpath, "ISRC").upper()
            track = by_isrc.get(isrc)
            if track is None:
                res["skipped"] += 1
                res["details"].append(
                    f"SKIP {fpath.name} — ISRC {isrc or '(none)'} not on canonical album"
                )
                return
            target = _canonical_target_path(track, cfg, library_root)
            if not apply:
                res["would_fix"] += 1
                res["details"].append(
                    f"OK   {fpath.name} — {track.album} / {track.album_artist}"
                    + (f" -> {target.relative_to(library_root)}" if target != fpath else "")
                )
                return
            old_lyrics = _read_lyrics(fpath)
            await embed_metadata_async(
                filepath=str(fpath),
                metadata=track,
                opts=EmbedOptions(
                    enrich=True,
                    enrich_providers=list(ENRICH_PROVIDERS),
                    embed_lyrics=lyrics,
                    lyrics_providers=list(lyrics_providers or []),
                    cover_url=track.cover_url or "",
                ),
                cover_data=cover_data,
            )
            if cover_data:
                await asyncio.to_thread(embed_cover, fpath, cover_data)
            try:
                await asyncio.to_thread(retag_core_tags, fpath, track)
            except Exception as exc:
                llog.debug("  core-tag alignment failed for %s: %s", fpath.name, exc)
            if old_lyrics and not _read_lyrics(fpath):
                _write_lyrics(fpath, old_lyrics)
            if lyrics:
                lrc = read_lrc(fpath)
                if lrc:
                    write_lrc_sidecar(fpath, lrc)
            res["fixed"] += 1

            async with move_lock:
                if isrc in seen_isrc:
                    if backup_root is None:
                        raise RuntimeError("no backup directory for duplicate")
                    backup = _backup_file(fpath, library_root, backup_root)
                    prune_empty_parents(fpath, library_root)
                    res["deduped"] += 1
                    res["details"].append(f"DUP  {fpath.name} -> {backup}")
                    return
                seen_isrc.add(isrc)
                if fpath.resolve() != target.resolve():
                    if target.exists():
                        if backup_root is None:
                            raise RuntimeError("no backup directory for duplicate")
                        backup = _backup_file(fpath, library_root, backup_root)
                        prune_empty_parents(fpath, library_root)
                        res["deduped"] += 1
                        res["details"].append(f"DUP  {fpath.name} -> {backup} (target exists)")
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        moved = _move_with_lrc(fpath, target, library_root)
                        res["moved"] += 1
                        res["moved_files"].append(str(moved))
                        res["details"].append(f"MOVED {fpath.name} -> {moved.relative_to(library_root)}")
                else:
                    res["details"].append(f"OK   {fpath.name}")
        except Exception as exc:
            res["failed"] += 1
            res["failed_files"].append(fpath.name)
            res["details"].append(f"FAIL {fpath.name} — {exc}")
            llog.warning("  FAIL %s — %s", fpath.name, exc)
        finally:
            done = res["fixed"] + res["failed"] + res["skipped"] + res["would_fix"] + res["deduped"]
            if progress and len(flacs):
                await progress(min(done, len(flacs)), len(flacs), fpath.name)

    await asyncio.gather(*[process(f) for f in flacs])
    if progress:
        await progress(len(flacs), len(flacs), "Done")
    llog.info(
        "Folder %s — canonical %s; %d files: %d fixed, %d moved, %d deduped, %d failed, %d skipped",
        folder.name, _album.get("title", "?"), len(flacs), res["fixed"],
        res["moved"], res["deduped"], res["failed"], res["skipped"],
    )
    return res


async def fix_album_folder(
    folder: Path,
    *,
    apply: bool = False,
    progress=None,
    logger: logging.Logger | None = None,
    lyrics: bool = False,
    lyrics_providers: list[str] | None = None,
    cfg: dict | None = None,
    library_root: Path | None = None,
    backup_root: Path | None = None,
) -> dict:
    """Re-tag every FLAC directly inside `folder`."""
    llog = logger or log
    folder = Path(folder)
    flacs = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".flac")
    total = len(flacs)
    if total == 0:
        return {"total": 0, "fixed": 0, "moved": 0, "failed": 0, "skipped": 0,
                "would_fix": 0, "details": [], "moved_files": [], "failed_files": []}

    library_root = Path(library_root) if library_root is not None else Path(
        (cfg or {}).get("output_dir") or folder.parent
    )
    isrc_tags = []
    album_titles = []
    album_artists = []
    for p in flacs:
        try:
            isrc_tags.append(_read_tag(p, "ISRC").upper())
            album_titles.append(_read_tag(p, "ALBUM"))
            album_artists.append(_read_tag(p, "ALBUMARTIST"))
        except Exception:
            pass
    isrcs = [v for v in dict.fromkeys(isrc_tags) if v]
    folder_album = _majority(album_titles)
    folder_artist = _majority(album_artists)
    if isrcs and folder_album and folder_artist:
        canonical_cache: dict = {}
        found = await _canonical_album_for_tags(
            isrcs, folder_album, folder_artist, canonical_cache
        )
        if found:
            return await _fix_canonical_folder(
                folder, flacs, found, apply=apply, cfg=cfg,
                library_root=library_root, backup_root=backup_root,
                progress=progress, logger=llog, lyrics=lyrics,
                lyrics_providers=lyrics_providers, cache=canonical_cache,
            )

    from SpotiFLAC.client import SpotifyMetadataClient
    from SpotiFLAC.core.tagger import embed_metadata_async, EmbedOptions

    majority_album = _majority([_read_existing(f)["album"] for f in flacs])
    if apply:
        llog.info("Folder %s — majority album: %r", folder.name, majority_album or "(none)")

    spotify = SpotifyMetadataClient()
    sem = asyncio.Semaphore(MAX_CONCURRENT)
    cache: dict = {}

    res = {
        "total": total,
        "fixed": 0,
        "moved": 0,
        "failed": 0,
        "skipped": 0,
        "would_fix": 0,
        "details": [],
        "moved_files": [],
        "failed_files": [],
    }

    async def process(fpath: Path) -> None:
        async with sem:
            try:
                sid = get_spotify_id_from_file(fpath)
                isrc = _read_tag(fpath, "ISRC")
                track = None

                if sid:
                    try:
                        track = await spotify.get_track_async(sid)
                    except Exception as exc:
                        llog.warning("  Spotify track %s failed: %s", sid, exc)
                        track = None
                    if track is not None:
                        track = await _hydrate_album(spotify, track, cache)

                # A fresh Deezer download has no Spotify URL. Its ISRC is the
                # identity; the Deezer album endpoint supplies the album artist
                # and track position that the Spotify search fallback guessed.
                if (
                    track is None
                    or int(getattr(track, "total_tracks", 0) or 0) <= 0
                ) and isrc:
                    deezer_track = await _resolve_deezer(isrc, cache)
                    if deezer_track is not None:
                        track = deezer_track

                if track is None:
                    url = _read_tag(fpath, "URL")
                    if url and is_deezer_url(url):
                        try:
                            resolved = await fetch_deezer_tracks(url)
                        except Exception as exc:
                            llog.debug("  Deezer URL resolution failed: %s", exc)
                        else:
                            track = resolved[0] if resolved else None

                if track is None:
                    guess = _guess_metadata(fpath)
                    if not guess:
                        res["skipped"] += 1
                        res["details"].append(f"SKIP {fpath.name} — cannot resolve identity")
                        return
                    artist, title = guess
                    tracks = await spotify.search_tracks_async(f"{artist} {title}", limit=5)
                    if not tracks:
                        res["skipped"] += 1
                        res["details"].append(f"SKIP {fpath.name} — no Spotify match")
                        return
                    track = best_track_match(tracks, artist, title)
                    track = await _hydrate_album(spotify, track, cache)

                if not track or not getattr(track, "id", None):
                    res["failed"] += 1
                    res["failed_files"].append(fpath.name)
                    res["details"].append(f"FAIL {fpath.name} — no track metadata")
                    return

                if int(getattr(track, "total_tracks", 0) or 0) <= 0:
                    res["skipped"] += 1
                    res["details"].append(
                        f"SKIP {fpath.name} — album context unavailable "
                        f"(no TRACKTOTAL, not worth guessing)"
                    )
                    return

                track_isrc = str(getattr(track, "isrc", "") or "").strip()
                if isrc and track_isrc and isrc.upper() != track_isrc.upper():
                    res["skipped"] += 1
                    res["details"].append(
                        f"SKIP {fpath.name} — ISRC mismatch "
                        f"({isrc} != {track_isrc})"
                    )
                    return
                if isrc and not track_isrc:
                    track = track.model_copy(update={"isrc": isrc})

                if apply:
                    old_lyrics = _read_lyrics(fpath)
                    cover_data = await resolve_cover_data(track)
                    await embed_metadata_async(
                        filepath=str(fpath),
                        metadata=track,
                        opts=EmbedOptions(
                            enrich=True,
                            enrich_providers=list(ENRICH_PROVIDERS),
                            embed_lyrics=lyrics,
                            lyrics_providers=list(lyrics_providers or []),
                            cover_url=track.cover_url or "",
                        ),
                        cover_data=cover_data,
                    )
                    if cover_data:
                        # SpotiFLAC's tagger appends pictures instead of replacing
                        # them, so old (possibly wrong) covers survive.  Force a
                        # single clean cover.
                        await asyncio.to_thread(embed_cover, fpath, cover_data)
                    # The tagger writes DATE as the year only; keep the album's
                    # full date and the exact album-artist list. A failure here
                    # must not undo the successful re-tag above.
                    try:
                        await asyncio.to_thread(retag_core_tags, fpath, track)
                    except Exception as exc:
                        llog.debug("  core-tag alignment failed for %s: %s", fpath.name, exc)
                    res["fixed"] += 1
                else:
                    res["would_fix"] += 1

                res["details"].append(
                    f"OK   {fpath.name} — {track.album} / {track.album_artist}"
                )

                final_path = fpath
                if _is_foreign(track, folder, majority_album):
                    target_dir = folder.parent / sanitize(track.album, "Unknown Album")
                    if target_dir.resolve() != folder.resolve():
                        res["details"].append(
                            f"MOVED {fpath.name} -> {target_dir.name}/"
                        )
                        if apply:
                            new_path = _move_file(fpath, target_dir)
                            res["moved"] += 1
                            res["moved_files"].append(str(new_path))
                            final_path = new_path
                        else:
                            res["details"].append(
                                f"  (dry-run) would move into {target_dir.name}/"
                            )
                    else:
                        res["details"].append(f"  (stays in {folder.name}/)")

                if apply and old_lyrics and not _read_lyrics(final_path):
                    _write_lyrics(final_path, old_lyrics)

                if lyrics:
                    lrc = read_lrc(final_path)
                    if lrc:
                        write_lrc_sidecar(final_path, lrc)

            except Exception as exc:
                res["failed"] += 1
                res["failed_files"].append(fpath.name)
                res["details"].append(f"FAIL {fpath.name} — {exc}")
                llog.warning("  FAIL %s — %s", fpath.name, exc)

        done = res["fixed"] + res["failed"] + res["skipped"] + res["would_fix"]
        if progress and total:
            await progress(done, total, fpath.name)

    await asyncio.gather(*[process(f) for f in flacs])

    if progress and total:
        await progress(total, total, "Done")
    llog.info(
        "Folder %s — %d files: %d fixed, %d moved, %d failed, %d skipped",
        folder.name, total, res["fixed"], res["moved"], res["failed"], res["skipped"],
    )
    return res


async def fix_library(
    root: Path,
    *,
    apply: bool = False,
    progress=None,
    logger: logging.Logger | None = None,
    lyrics: bool = False,
    lyrics_providers: list[str] | None = None,
    max_folders: int = 2,
    cfg: dict | None = None,
    library_root: Path | None = None,
) -> dict:
    """Walk `root` and re-tag every album folder (dir containing FLACs).

    Never raises: an unreadable folder or a failed folder is reported in the
    result (`failed` / `error`) so the bot's command message never dies with
    a KeyError on a missing result key.
    """
    llog = logger or log
    root = Path(root)
    library_root = Path(library_root) if library_root is not None else (
        Path(cfg["output_dir"]) if cfg and cfg.get("output_dir") else root
    )
    agg = {"folders": 0, "total": 0, "fixed": 0, "moved": 0,
           "failed": 0, "skipped": 0, "would_fix": 0, "deduped": 0,
           "details": [], "moved_files": [], "failed_files": []}
    backup_root = data_dir() / "backups" / f"fixmetadata_{int(time.time())}" if apply else None

    try:
        folders = [d for d in [root, *root.rglob("*")] if d.is_dir()]
        todo = []
        for d in folders:
            try:
                if any(p.suffix.lower() == ".flac" for p in d.iterdir()):
                    todo.append(d)
            except OSError as exc:
                llog.warning("Skipping unreadable folder %s: %s", d, exc)
    except Exception as exc:
        llog.exception("Failed to scan %s", root)
        agg["error"] = str(exc)
        return agg

    if not todo:
        llog.info("No FLAC folders found under %s", root)
        return agg

    agg["folders"] = len(todo)
    reset_progress_manager()  # once, before any concurrent folder starts

    sem = asyncio.Semaphore(max(1, max_folders))
    agg_lock = asyncio.Lock()
    completed = 0

    async def process_folder(folder: Path) -> None:
        nonlocal completed
        async with sem:
            if progress:
                try:
                    await progress(0, len(todo), f"Folder: {folder.relative_to(root)}")
                except Exception as exc:
                    llog.warning("Progress update failed: %s", exc)
            try:
                sub = await fix_album_folder(
                    folder, apply=apply, progress=None, logger=llog,
                    lyrics=lyrics, lyrics_providers=lyrics_providers,
                    cfg=cfg, library_root=library_root, backup_root=backup_root,
                )
            except Exception as exc:
                llog.exception("Folder %s failed", folder)
                sub = {
                    "total": 0, "fixed": 0, "moved": 0, "failed": 1,
                    "skipped": 0, "would_fix": 0, "deduped": 0, "details": [],
                    "moved_files": [], "failed_files": [str(folder)],
                }
                async with agg_lock:
                    agg["failed"] += 1
                    agg["failed_files"].append(str(folder))
                    agg["details"].append(f"FAIL {folder} — {exc}")
            else:
                async with agg_lock:
                    for key in ("total", "fixed", "moved", "failed", "skipped", "would_fix", "deduped"):
                        agg[key] += sub.get(key, 0)
                    agg["details"].extend(sub["details"])
                    agg["moved_files"].extend(sub["moved_files"])
                    agg["failed_files"].extend(sub["failed_files"])
                    for key in ("details", "moved_files", "failed_files"):
                        if len(agg[key]) > _MAX_AGG_LIST:
                            del agg[key][:-_MAX_AGG_LIST]
            async with agg_lock:
                completed += 1
                done = completed
            if progress:
                try:
                    await progress(done, len(todo), f"Folder: {folder.relative_to(root)}")
                except Exception as exc:
                    llog.warning("Progress update failed: %s", exc)

    await asyncio.gather(*[process_folder(f) for f in todo])

    if progress:
        try:
            await progress(len(todo), len(todo), "Done")
        except Exception as exc:
            llog.warning("Progress update failed: %s", exc)
    return agg


async def _main() -> None:
    parser = argparse.ArgumentParser(
        description="Re-tag FLAC metadata via SpotiFLAC (Deezer-first enrichment)."
    )
    parser.add_argument("folder", help="Album folder or library root to process")
    parser.add_argument(
        "--apply", action="store_true",
        help="Write changes. Default is a read-only dry run.",
    )
    parser.add_argument(
        "--lyrics", action="store_true",
        help="Also fetch and embed lyrics (slow). Default keeps existing lyrics as-is.",
    )
    parser.add_argument(
        "--parallel", type=int, default=2, metavar="N",
        help="Album folders processed concurrently (default: 2).",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    silence_spotiflac_loggers()

    target = Path(args.folder).expanduser()
    if not target.is_dir():
        log.error("Not a directory: %s", target)
        sys.exit(1)

    mode = "APPLY" if args.apply else "DRY-RUN"
    log.info("=== fix_metadata %s: %s ===", mode, target)

    cfg = load_config(log)
    configured_root = Path(cfg.get("output_dir") or target)
    try:
        library_root = configured_root if target.resolve().is_relative_to(configured_root.resolve()) else target
    except OSError:
        library_root = target
    res = await fix_library(
        target, apply=args.apply, logger=log, lyrics=args.lyrics,
        max_folders=args.parallel, cfg=cfg, library_root=library_root,
    )

    log.info("")
    log.info("=== Results ===")
    for key in ("folders", "total", "fixed", "would_fix", "moved", "deduped", "failed", "skipped"):
        if key in res:
            log.info("  %s: %d", key, res[key])
    if res["details"]:
        log.info("")
        log.info("  Per-file plan:")
        for d in res["details"]:
            log.info("    %s", d)
    if res["failed_files"]:
        log.info("")
        log.info("  Failed files:")
        for f in res["failed_files"]:
            log.info("    %s", f)
    if res["moved_files"]:
        log.info("")
        log.info("  Moved files:")
        for f in res["moved_files"]:
            log.info("    %s", f)


if __name__ == "__main__":
    asyncio.run(_main())
