"""Fast Deezer search for the Laila tab (front end, stdlib only).

Deezer's public API needs no credentials. We query three endpoints in
parallel — tracks, albums and playlists — and normalise them to the shape
`api.py` already exposes to Laila. Keeping this in the parent means no
SpotiFLAC import and no short-lived subprocess for every search.
"""

from __future__ import annotations

import http.client
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable
from urllib.parse import urlencode

DEEZER_HOST = "api.deezer.com"
DEFAULT_TIMEOUT = 15
MAX_LIMIT = 50
# Search is interactive: do not let one slow endpoint hold the whole result
# for the full HTTP timeout. Return whatever finished by this deadline.
SEARCH_DEADLINE_SECONDS = 8
USER_AGENT = "spoty_loop/1.0"


class DeezerError(Exception):
    """Deezer could not answer, or answered with an API error."""


def _get_json(path: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """One HTTPS GET against api.deezer.com, no redirects, no cookies."""
    for attempt in (0, 1):
        conn = http.client.HTTPSConnection(DEEZER_HOST, timeout=timeout)
        try:
            conn.request(
                "GET",
                path,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            response = conn.getresponse()
            raw = response.read()
            if response.status != 200:
                if attempt == 0 and response.status == 429:
                    time.sleep(1)
                    continue
                raise DeezerError(f"Deezer returned HTTP {response.status}")
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise DeezerError("Deezer returned invalid JSON") from exc
            if isinstance(payload, dict) and payload.get("error"):
                error = payload["error"]
                message = (
                    error.get("message") if isinstance(error, dict) else str(error)
                )
                text = str(message or "").lower()
                if attempt == 0 and (
                    "quota" in text or "too many requests" in text
                ):
                    time.sleep(1)
                    continue
                raise DeezerError(f"Deezer: {message or 'request failed'}")
            if not isinstance(payload, dict):
                raise DeezerError("Deezer returned an invalid response")
            return payload
        except DeezerError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise DeezerError("Cannot reach Deezer") from exc
        finally:
            conn.close()
    raise DeezerError("Deezer request failed")


def _cover(item: dict, *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.startswith("https://"):
            return value
    return ""


def _duration_ms(item: dict) -> int:
    try:
        return max(0, int(item.get("duration") or 0)) * 1000
    except (TypeError, ValueError):
        return 0


def _track(item: object) -> dict | None:
    if not isinstance(item, dict) or not item.get("id"):
        return None
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    artist = item.get("artist") if isinstance(item.get("artist"), dict) else {}
    return {
        "id": str(item["id"]),
        "title": str(item.get("title") or ""),
        "artists": str(artist.get("name") or ""),
        "album": str(album.get("title") or ""),
        "albumId": str(album.get("id") or ""),
        "artistId": str(artist.get("id") or ""),
        "trackPosition": int(item.get("track_position") or 0),
        "diskNumber": int(item.get("disk_number") or 1),
        "durationMs": _duration_ms(item),
        "url": f"https://www.deezer.com/track/{item['id']}",
        # List rows are ~48-56 px. 250-500 px is plenty and much cheaper than
        # the 1000 px cover_xl; the download path still fetches the large one.
        "cover": _cover(album, "cover_medium", "cover_big", "cover_xl"),
        "explicit": bool(item.get("explicit_lyrics")),
        "isrc": str(item.get("isrc") or ""),
    }


def _album(item: object) -> dict | None:
    if not isinstance(item, dict) or not item.get("id"):
        return None
    artist = item.get("artist") if isinstance(item.get("artist"), dict) else {}
    return {
        "id": str(item["id"]),
        "name": str(item.get("title") or ""),
        "artists": str(artist.get("name") or ""),
        "artistId": str(artist.get("id") or ""),
        "releaseDate": str(item.get("release_date") or ""),
        "recordType": str(item.get("record_type") or ""),
        "nbTracks": int(item.get("nb_tracks") or 0),
        "url": f"https://www.deezer.com/album/{item['id']}",
        "cover": _cover(item, "cover_medium", "cover_big", "cover_xl"),
    }


def _playlist(item: object) -> dict | None:
    if not isinstance(item, dict) or not item.get("id"):
        return None
    user = item.get("user") if isinstance(item.get("user"), dict) else {}
    if not user and isinstance(item.get("creator"), dict):
        user = item["creator"]
    return {
        "id": str(item["id"]),
        "name": str(item.get("title") or ""),
        "owner": str(user.get("name") or ""),
        "releaseDate": str(item.get("creation_date") or ""),
        "url": f"https://www.deezer.com/playlist/{item['id']}",
        "cover": _cover(item, "picture_medium", "picture_big", "picture_xl"),
    }


def _artist(item: object) -> dict | None:
    if not isinstance(item, dict) or not item.get("id"):
        return None
    return {
        "id": str(item["id"]),
        "name": str(item.get("name") or ""),
        "nbAlbum": int(item.get("nb_album") or 0),
        "nbFan": int(item.get("nb_fan") or 0),
        "url": f"https://www.deezer.com/artist/{item['id']}",
        "picture": _cover(item, "picture_medium", "picture_big", "picture_xl"),
    }


def _items(payload: dict, mapper: Callable[[object], dict | None]) -> list[dict]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    return [item for item in (mapper(value) for value in data) if item is not None]


def search(
    query: str,
    limit: int = 20,
    timeout: int = DEFAULT_TIMEOUT,
    fetch: Callable[[str], dict] | None = None,
) -> dict:
    """Search tracks, albums and playlists on Deezer.

    `fetch` is injectable for tests; it receives one API path and returns the
    decoded JSON object. The default performs a real HTTPS request.
    """
    text = (query or "").strip()
    if not text:
        raise DeezerError("query is required")
    try:
        size = max(1, min(MAX_LIMIT, int(limit)))
    except (TypeError, ValueError) as exc:
        raise DeezerError("limit must be an integer") from exc

    deadline = max(1, min(timeout, SEARCH_DEADLINE_SECONDS))
    getter = fetch or (lambda path: _get_json(path, deadline))
    common = urlencode({"q": text, "limit": size})
    endpoints = (
        ("tracks", f"/search?{common}"),
        ("albums", f"/search/album?{common}"),
        ("playlists", f"/search/playlist?{common}"),
        ("artists", f"/search/artist?{common}"),
    )

    results: dict[str, dict] = {}
    errors: list[BaseException] = []
    executor = ThreadPoolExecutor(max_workers=4)
    futures = {executor.submit(getter, path): kind for kind, path in endpoints}
    try:
        for future in as_completed(futures, timeout=deadline):
            kind = futures[future]
            try:
                results[kind] = future.result()
            except BaseException as exc:  # noqa: BLE001 - one endpoint may fail
                errors.append(exc)
    except TimeoutError:
        # Return whatever arrived; the remaining requests are abandoned.
        pass
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    if not results:
        detail = str(errors[0]) if errors else "timed out"
        raise DeezerError(f"Deezer search failed: {detail}")

    return {
        "tracks": _items(results.get("tracks", {}), _track),
        "albums": _items(results.get("albums", {}), _album),
        "playlists": _items(results.get("playlists", {}), _playlist),
        "artists": _items(results.get("artists", {}), _artist),
    }


ARTIST_ALBUM_LIMIT = 100
ALBUM_TRACK_PAGE = 100
ALBUM_TRACK_LIMIT = 1000


def _numeric_id(value: str, label: str) -> str:
    text = str(value or "").strip()
    if not text.isdigit():
        raise DeezerError(f"{label} id is invalid")
    return text


def artist_detail(
    artist_id: str,
    limit: int = ARTIST_ALBUM_LIMIT,
    timeout: int = DEFAULT_TIMEOUT,
    fetch: Callable[[str], dict] | None = None,
) -> dict:
    """Artist metadata plus its albums, newest Deezer order."""
    artist_id = _numeric_id(artist_id, "artist")
    try:
        size = max(1, min(ARTIST_ALBUM_LIMIT, int(limit)))
    except (TypeError, ValueError) as exc:
        raise DeezerError("limit must be an integer") from exc

    getter = fetch or (lambda path: _get_json(path, timeout))
    artist_payload = getter(f"/artist/{artist_id}")
    albums_payload = getter(
        f"/artist/{artist_id}/albums?" + urlencode({"limit": size, "index": 0})
    )
    artist = _artist(artist_payload)
    if not artist:
        raise DeezerError("Deezer returned an invalid artist")
    return {"artist": artist, "albums": _items(albums_payload, _album)}


def album_detail(
    album_id: str,
    limit: int = ALBUM_TRACK_LIMIT,
    timeout: int = DEFAULT_TIMEOUT,
    fetch: Callable[[str], dict] | None = None,
) -> dict:
    """Album metadata plus its ordered tracks, paging Deezer's track endpoint."""
    album_id = _numeric_id(album_id, "album")
    try:
        max_tracks = max(1, min(ALBUM_TRACK_LIMIT, int(limit)))
    except (TypeError, ValueError) as exc:
        raise DeezerError("limit must be an integer") from exc

    getter = fetch or (lambda path: _get_json(path, timeout))
    album_payload = getter(f"/album/{album_id}")
    album = _album(album_payload)
    if not album:
        raise DeezerError("Deezer returned an invalid album")

    tracks: list[dict] = []
    seen: set[str] = set()
    index = 0
    total = int(album_payload.get("nb_tracks") or 0)
    while index < max_tracks:
        page = getter(
            f"/album/{album_id}/tracks?"
            + urlencode({"limit": min(ALBUM_TRACK_PAGE, max_tracks - index), "index": index})
        )
        data = page.get("data") if isinstance(page, dict) else None
        if not isinstance(data, list) or not data:
            break
        for item in data:
            track = _track(item)
            if not track or track["id"] in seen:
                continue
            seen.add(track["id"])
            tracks.append(track)
        fetched = len(data)
        index += fetched
        if fetched < ALBUM_TRACK_PAGE or (total and index >= total):
            break

    return {"album": album, "tracks": tracks}
