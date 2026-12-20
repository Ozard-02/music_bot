"""Deezer album metadata hydration for Spotify-link jobs (subprocess only).

Laila already sends Deezer links, so its metadata is Deezer-native.  Telegram
links and searches are resolved by SpotiFLAC through Spotify, whose casing,
featured-artist credits, Unicode decoration and album editions differ from
Deezer and used to split the same album across folders.  This module resolves
each resolved album/group on Deezer once and substitutes the matching Deezer
album tracks, falling back to the original Spotify metadata when no confident
match exists.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from urllib.parse import quote

from deezer_meta import (
    DeezerMetadataError,
    _album_bundle,
    _client,
    _get,
)

log = logging.getLogger("spoty_loop.album_meta")

_SEARCH_ALBUM_LIMIT = 8
_MAX_CANDIDATES = 6


def norm_key(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text.casefold()


def _norm_title(value: object) -> str:
    return norm_key(value)


def _album_artist_of(album: dict) -> str:
    artist = album.get("artist")
    if isinstance(artist, dict):
        return str(artist.get("name") or "")
    return ""


def _date_key(album: dict) -> str:
    return str(album.get("release_date") or "")


async def _album_candidates(
    client,
    isrcs: list[str],
    album_title: str,
    album_artist: str,
) -> list[str]:
    ids: list[str] = []
    def add(aid: object) -> None:
        value = str(aid or "").strip()
        if value and value not in ids:
            ids.append(value)

    if album_title:
        q = " ".join(part for part in (album_title, album_artist) if part).strip()
        try:
            payload = await _get(
                client,
                f"/search/album?q={quote(q)}&limit={_SEARCH_ALBUM_LIMIT}",
            )
            wanted = _norm_title(album_title)
            for item in payload.get("data") or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if _norm_title(item.get("title")) == wanted:
                    add(item["id"])
        except DeezerMetadataError as exc:
            log.debug("[album_meta] Deezer album search failed: %s", exc)

    for isrc in isrcs[:2]:
        if not isrc:
            continue
        try:
            data = await _get(client, f"/track/isrc:{isrc}")
        except DeezerMetadataError as exc:
            log.debug("[album_meta] Deezer ISRC lookup %s failed: %s", isrc, exc)
            continue
        album = data.get("album") if isinstance(data.get("album"), dict) else {}
        add(album.get("id"))
    return ids[:_MAX_CANDIDATES]


def _track_matches(track, album_track) -> bool:
    if track.isrc and album_track.isrc:
        return track.isrc.upper() == album_track.isrc.upper()
    if _norm_title(track.title) != _norm_title(album_track.title):
        return False
    dur_a = int(getattr(track, "duration_ms", 0) or 0)
    dur_b = int(getattr(album_track, "duration_ms", 0) or 0)
    if dur_a and dur_b and abs(dur_a - dur_b) > 4000:
        return False
    return True


async def resolve_canonical_album(
    isrcs: list[str],
    album_title: str = "",
    album_artist: str = "",
    *,
    timeout: int = 15,
    require_title: bool = False,
) -> tuple[dict, list] | None:
    """Pick one Deezer album for an existing album/group.

    Prefers albums matching the input ISRCs; among same-title/artist editions
    with a substantial overlap, the latest release wins.  Returns None rather
    than guessing when nothing matches confidently.
    """
    clean_isrcs = [str(v or "").strip().upper() for v in isrcs if str(v or "").strip()]
    wanted_isrcs = set(clean_isrcs)
    wanted_title = _norm_title(album_title)
    wanted_artist = _norm_title(album_artist)
    scored = []
    async with _client(timeout) as client:
        ids = await _album_candidates(client, clean_isrcs, album_title, album_artist)
        for aid in ids:
            try:
                album, tracks = await _album_bundle(client, aid)
            except DeezerMetadataError as exc:
                log.debug("[album_meta] Deezer album %s failed: %s", aid, exc)
                continue
            track_isrcs = {t.isrc.upper() for t in tracks if t.isrc}
            matched = len(wanted_isrcs & track_isrcs)
            title_match = bool(wanted_title and _norm_title(album.get("title")) == wanted_title)
            artist_match = bool(
                wanted_artist
                and _norm_title(_album_artist_of(album)) == wanted_artist
            )
            scored.append(
                {
                    "id": aid,
                    "album": album,
                    "tracks": tracks,
                    "matched": matched,
                    "title_match": title_match,
                    "artist_match": artist_match,
                }
            )
    if not scored:
        return None
    if require_title and wanted_title:
        scored = [c for c in scored if c["title_match"]]
        if not scored:
            return None
    max_matched = max(c["matched"] for c in scored)
    confident = [
        c for c in scored
        if c["matched"] > 0
        and (c["title_match"] or c["matched"] >= max(1, max_matched))
    ]
    if not confident and wanted_isrcs:
        # ISRC lookup may fail for very new/national releases; exact album
        # title match is still usable for hydration when the caller asked for
        # a known album.
        if not require_title:
            confident = [
                c for c in scored
                if c["title_match"] and (not wanted_artist or c["artist_match"])
            ]
    if not confident:
        return None
    strong = [c for c in confident if c["matched"] >= max(1, max_matched // 2)]
    if not strong:
        strong = confident
    # Prefer the latest edition among strong matches; then more matches.
    best = max(
        strong,
        key=lambda c: (
            c["title_match"] and c["artist_match"],
            _date_key(c["album"]),
            c["matched"],
            len(c["tracks"]),
        ),
    )
    return best["album"], best["tracks"]


def _match_group_tracks(group: list, canonical_tracks: list) -> list:
    by_isrc = {t.isrc.upper(): t for t in canonical_tracks if getattr(t, "isrc", "")}
    unused = list(canonical_tracks)
    result = []
    for src in group:
        isrc = str(getattr(src, "isrc", "") or "").strip().upper()
        found = by_isrc.get(isrc) if isrc else None
        if found is None:
            for cand in unused:
                if _track_matches(src, cand):
                    found = cand
                    break
        if found is not None:
            if found in unused:
                unused.remove(found)
            result.append(found)
        else:
            result.append(src)
    return result


async def hydrate_tracks_from_deezer(tracks: list, *, timeout: int = 10) -> list:
    """Return tracks with album metadata replaced by matching Deezer tracks.

    Groups by (album, album artist); one album lookup per group.  If no group
    matched, the exact input list is returned unchanged so callers can keep
    the legacy Spotify download path.
    """
    if not tracks:
        return tracks
    groups: dict[tuple[str, str], list[int]] = {}
    for idx, track in enumerate(tracks):
        key = (
            _norm_title(getattr(track, "album", "")),
            _norm_title(getattr(track, "album_artist", "") or getattr(track, "first_artist", "")),
        )
        groups.setdefault(key, []).append(idx)

    result = list(tracks)
    changed = False
    sem = asyncio.Semaphore(3)

    async def one(key, indices):
        nonlocal changed
        group = [tracks[i] for i in indices]
        album_title = str(getattr(group[0], "album", "") or "")
        album_artist = str(
            getattr(group[0], "album_artist", "")
            or getattr(group[0], "first_artist", "")
            or ""
        )
        isrcs = [str(getattr(t, "isrc", "") or "") for t in group]
        async with sem:
            try:
                found = await asyncio.wait_for(
                    resolve_canonical_album(
                        isrcs, album_title, album_artist, timeout=timeout
                    ),
                    timeout=timeout * 2,
                )
            except Exception as exc:  # noqa: BLE001 - hydration is best effort
                log.debug("[album_meta] hydrate %r failed: %s", album_title, exc)
                return
        if not found:
            return
        _album, dz_tracks = found
        mapped = _match_group_tracks(group, dz_tracks)
        for idx, new_track in zip(indices, mapped):
            if new_track is not tracks[idx]:
                result[idx] = new_track
                changed = True

    await asyncio.gather(*[one(k, v) for k, v in groups.items()])
    return result if changed else tracks
