from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from SpotiFLAC import TrackMetadata

# SpotiFLAC folder sanitizer: `re.sub(r'[<>:"/\\|?*]', "_", ...)` with no
# whitespace normalization (SpotiFLAC/downloader.py `_track_output_dir_async`).
_SPOTIFLAC_FOLDER_RE = re.compile(r'[<>:"/\\|?*]')


def sanitize(text: str, fallback: str = "Unknown") -> str:
    if not text:
        return fallback
    # Strip control characters (newlines/tabs in tags) before they can become
    # awkward filenames, and keep path separators out of a single component.
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", str(text))
    cleaned = re.sub(r"/", "\u2215", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # "." / ".." are valid strings but not safe path components.
    if cleaned in (".", ".."):
        return fallback
    return cleaned or fallback


def folder_key(value: object) -> str:
    """Case/punctuation/accent-insensitive key for reusing artist/album dirs.

    Falls back to plain NFKC + casefold for scripts whose names have no Latin
    characters, so non-Latin artists never collapse into one empty key.
    """
    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not raw:
        return ""
    decomposed = unicodedata.normalize("NFKD", raw)
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    key = re.sub(r"[^0-9a-z]+", " ", ascii_text.casefold()).strip()
    if key:
        return key
    return re.sub(r"\s+", " ", raw.casefold())


def resolve_existing_child(parent: Path, name: str) -> str:
    """Reuse an existing directory matching `name` by folder_key, if any."""
    try:
        if (parent / name).is_dir():
            return name
        if not parent.is_dir():
            return name
    except OSError:
        return name
    key = folder_key(name)
    if not key:
        return name
    matches: list[str] = []
    try:
        for entry in parent.iterdir():
            try:
                if entry.is_dir() and not entry.name.startswith(".") and folder_key(entry.name) == key:
                    matches.append(entry.name)
            except OSError:
                continue
    except OSError:
        return name
    if not matches:
        return name
    return sorted(matches)[0]


def _make_relative_path(track: TrackMetadata, cfg: dict) -> str:
    _san = sanitize
    artist = _san(track.first_artist if cfg["first_artist_only"] else track.artists)
    album_artist = _san(track.album_artist)
    album = _san(track.album)
    title = _san(track.title)
    filename = cfg["filename_format"].format(artist=artist, title=title)
    root_raw = cfg.get("output_dir")
    if root_raw:
        root = Path(root_raw)
        artist_dir = resolve_existing_child(root, album_artist)
        album_dir = resolve_existing_child(root / artist_dir, album)
    else:
        artist_dir, album_dir = album_artist, album
    return str(Path(artist_dir) / album_dir / f"{filename}.flac")


def track_relative_path(track: TrackMetadata, cfg: dict) -> str:
    return _make_relative_path(track, cfg)


def spotiflac_track_relative_path(track: TrackMetadata, cfg: dict) -> str:
    """The path SpotiFLAC really writes, mirroring its own code exactly.

    Folders: first_artist/album with `[<>:"/\\|?*]` replaced by `_` (no
    whitespace normalization).  Filename: SpotiFLAC's `build_filename()`
    (chars *removed*, whitespace collapsed).  Reusing the installed package's
    own functions keeps parity by construction.

    Import is lazy: this is only ever called from the subprocess (downloader),
    so the parent never touches SpotiFLAC.
    """
    from SpotiFLAC.core.models import build_filename

    parts: list[str] = []
    if cfg.get("use_artist_subfolders", True):
        parts.append(_SPOTIFLAC_FOLDER_RE.sub("_", track.first_artist or ""))
    if cfg.get("use_album_subfolders", True):
        parts.append(_SPOTIFLAC_FOLDER_RE.sub("_", track.album or ""))
    filename = build_filename(
        track,
        cfg["filename_format"],
        first_artist_only=cfg["first_artist_only"],
    )
    return str(Path(*parts) / filename) if parts else filename


def on_disk_relative_path(
    track: TrackMetadata, cfg: dict, min_bytes: int = 1
) -> str | None:
    """Return the relative path of the file on disk, whichever naming exists.

    Our path wins; SpotiFLAC's sanitized path is the fallback for older
    downloads or failed renames (e.g. AC/DC -> AC_DC).  None when neither file
    exists.  Files smaller than `min_bytes` (default 1) count as missing, so a
    0-byte placeholder is re-downloaded instead of skipped forever.
    """
    root = Path(cfg["output_dir"])
    for rel in (
        track_relative_path(track, cfg),
        spotiflac_track_relative_path(track, cfg),
    ):
        path = root / rel
        try:
            if path.is_file() and path.stat().st_size >= min_bytes:
                return rel
        except OSError:
            continue
    return None


def partition_tracks(
    tracks: list[TrackMetadata],
    cfg: dict,
    skip_titles: set[str] | None = None,
) -> tuple[list[TrackMetadata], list[TrackMetadata], list[TrackMetadata]]:
    """Dedupe by `track.id`, then split into (existing, given_up, missing).

    `existing` are already on disk, `given_up` have a title in `skip_titles`
    (never downloaded again), everything else is `missing`. Order preserved.
    """
    seen: set[str] = set()
    unique: list[TrackMetadata] = []
    for t in tracks:
        if t.id not in seen:
            seen.add(t.id)
            unique.append(t)

    skip = skip_titles or set()
    existing: list[TrackMetadata] = []
    given_up: list[TrackMetadata] = []
    missing: list[TrackMetadata] = []
    for t in unique:
        if on_disk_relative_path(t, cfg):
            existing.append(t)
        elif t.id in skip or t.title in skip:
            given_up.append(t)
        else:
            missing.append(t)
    return existing, given_up, missing


def get_jpeg_dimensions(data: bytes) -> tuple[int, int]:
    if data[:2] != b"\xff\xd8":
        return (0, 0)
    i = 2
    while i < len(data) - 1:
        if data[i] != 0xFF:
            break
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            if i + 10 > len(data):
                break
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return (w, h)
        if marker in (0xD9,):
            break
        seg_len = ((data[i + 2] << 8) | data[i + 3]) & 0xFFFF
        i += 2 + seg_len
    return (0, 0)


def prune_empty_parents(path: Path, root: Path) -> None:
    """Remove empty ancestor directories of `path` up to (but excluding) `root`.

    Refuses to walk outside `root`: a stale/wrong relative path must never
    prune empty directories elsewhere on the filesystem.
    """
    parent = path.parent
    try:
        parent.relative_to(root)
    except ValueError:
        return
    while parent != root:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent