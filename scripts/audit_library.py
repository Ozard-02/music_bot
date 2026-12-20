#!/usr/bin/env python3
"""Read-only metadata consistency audit for a music library tree."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mutagen.flac import FLAC

from track_utils import folder_key, sanitize

log = logging.getLogger("audit_library")
MAX_EXAMPLES = 8
CATEGORIES = (
    "multi_album_tag", "multi_albumartist", "multi_date", "multi_upc",
    "multi_releasetype", "multi_cover", "multi_tracktotal",
    "more_files_than_tracktotal", "dup_isrc_in_folder",
    "dup_title_in_folder", "dup_tracknum_in_folder", "missing_cover",
    "cross_folder_isrc", "same_album_multiple_artist_folders",
    "duplicate_artist_folders",
)


def _first(audio, tag: str) -> str:
    return (audio.get(tag) or [""])[0].strip()


def _int(value: str) -> int:
    try:
        return int(str(value).split("/")[0])
    except (TypeError, ValueError):
        return 0


def audit_library(root: str | Path) -> dict:
    root = Path(root)
    folders: dict[str, list[dict]] = defaultdict(list)
    total = 0
    unreadable = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("temp", "_extras")]
        fl = [f for f in files if f.lower().endswith(".flac")]
        if not fl:
            continue
        folder = str(Path(dirpath).relative_to(root))
        for name in sorted(fl):
            path = Path(dirpath) / name
            try:
                audio = FLAC(str(path))
            except Exception:
                unreadable += 1
                continue
            total += 1
            cover = hashlib.md5(audio.pictures[0].data).hexdigest() if audio.pictures else ""
            folders[folder].append({
                "file": name,
                "album": _first(audio, "ALBUM"),
                "albumartist": _first(audio, "ALBUMARTIST"),
                "date": _first(audio, "DATE"),
                "upc": _first(audio, "UPC"),
                "releasetype": _first(audio, "RELEASETYPE"),
                "track": _int(_first(audio, "TRACKNUMBER")),
                "disc": _int(_first(audio, "DISCNUMBER")),
                "total": _int(_first(audio, "TRACKTOTAL")),
                "title": _first(audio, "TITLE").casefold(),
                "isrc": _first(audio, "ISRC").upper(),
                "cover": cover,
            })

    counts: Counter = Counter()
    examples: dict[str, list] = {k: [] for k in CATEGORIES}

    def add(kind: str, example) -> None:
        counts[kind] += 1
        if len(examples[kind]) < MAX_EXAMPLES:
            examples[kind].append(example)

    isrc_folders: dict[str, set[str]] = defaultdict(set)
    album_folders: dict[tuple[str, str], set[str]] = defaultdict(set)
    for folder, items in sorted(folders.items()):
        def vals(key):
            return {x[key] for x in items if x[key]}
        for kind, key in (
            ("multi_album_tag", "album"),
            ("multi_albumartist", "albumartist"),
            ("multi_date", "date"),
            ("multi_upc", "upc"),
            ("multi_releasetype", "releasetype"),
            ("multi_cover", "cover"),
            ("multi_tracktotal", "total"),
        ):
            v = vals(key)
            if len(v) > 1:
                add(kind, {"folder": folder, "values": sorted(v)[:6]})
        if any(not x["cover"] for x in items):
            add("missing_cover", folder)
        totals = vals("total")
        if totals:
            mx = max(int(v) for v in totals)
            if len(items) > mx:
                add("more_files_than_tracktotal", {"folder": folder, "files": len(items), "totals": sorted(totals)})
        for kind, key in (
            ("dup_isrc_in_folder", "isrc"),
            ("dup_title_in_folder", "title"),
        ):
            c = Counter(x[key] for x in items if x[key])
            dups = [k for k, n in c.items() if n > 1]
            if dups:
                add(kind, {"folder": folder, "values": dups[:5]})
        c = Counter((x["disc"], x["track"]) for x in items if x["track"])
        dups = [k for k, n in c.items() if n > 1]
        if dups:
            add("dup_tracknum_in_folder", {"folder": folder, "disc_tracks": dups[:5]})
        for x in items:
            if x["isrc"]:
                isrc_folders[x["isrc"]].add(folder)
            if x["album"]:
                top = folder.split("/")[0]
                album_folders[(x["album"].casefold(), top)].add(folder)

    for isrc, fs in sorted(isrc_folders.items()):
        if len(fs) > 1:
            add("cross_folder_isrc", {"isrc": isrc, "folders": sorted(fs)[:4]})
    # Same album title under more than one artist top folder
    by_album: dict[str, set[str]] = defaultdict(set)
    for (album, top), fs in album_folders.items():
        if album:
            by_album[album].add(top)
    for album, tops in sorted(by_album.items()):
        if len(tops) > 1:
            add("same_album_multiple_artist_folders", {"album": album, "artists": sorted(tops)[:6]})
    # Duplicate top-level artist folders (case/punctuation/accent keys)
    tops = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in ("temp", "_extras"))
    keys: dict[str, list[str]] = defaultdict(list)
    for t in tops:
        key = folder_key(t)
        if key:
            keys[key].append(t)
    for key, names in sorted(keys.items()):
        if len(names) > 1:
            add("duplicate_artist_folders", {"key": key, "folders": names})

    issues = {k: counts[k] for k in CATEGORIES if counts[k]}
    return {
        "ok": not issues,
        "root": str(root),
        "flacs": total,
        "folders": len(folders),
        "unreadable": unreadable,
        "issues": issues,
        "examples": {k: v for k, v in examples.items() if counts[k]},
    }


def summary_text(result: dict) -> str:
    lines = [
        f"Library audit: {result['flacs']} FLAC files, {result['folders']} folders"
        + (f", {result['unreadable']} unreadable" if result.get("unreadable") else ""),
    ]
    if result["ok"]:
        lines.append("No metadata consistency problems found.")
        return "\n".join(lines)
    for kind, count in result["issues"].items():
        lines.append(f"  {kind}: {count}")
        for ex in result["examples"].get(kind, [])[:3]:
            lines.append(f"    - {ex}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only library metadata audit")
    parser.add_argument("folder", help="Library root or album folder")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    target = Path(args.folder).expanduser()
    if not target.is_dir():
        log.error("Not a directory: %s", target)
        sys.exit(1)
    result = audit_library(target)
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else summary_text(result))


if __name__ == "__main__":
    main()
