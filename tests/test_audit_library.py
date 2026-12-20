"""Tests for the read-only library metadata audit."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts.audit_library import audit_library


def _audio(**tags):
    a = MagicMock()
    a.pictures = []

    def get(key, default=None):
        value = tags.get(key)
        return [value] if value else default

    a.get.side_effect = get
    return a


def test_audit_flags_inconsistent_album_and_duplicates(tmp_path):
    lib = tmp_path / "lib"
    (lib / "Mace" / "ALBUM").mkdir(parents=True)
    (lib / "MACE" / "ALBUM").mkdir(parents=True)
    for rel in ("Mace/ALBUM/a.flac", "Mace/ALBUM/b.flac", "MACE/ALBUM/c.flac"):
        (lib / rel).write_bytes(b"x")

    audios = {
        "a.flac": _audio(ALBUM="ALBUM", ALBUMARTIST="Mace", ISRC="ISRC1", TRACKNUMBER="1", TRACKTOTAL="2", TITLE="A"),
        "b.flac": _audio(ALBUM="OTHER", ALBUMARTIST="Mace", ISRC="ISRC1", TRACKNUMBER="1", TRACKTOTAL="2", TITLE="A"),
        "c.flac": _audio(ALBUM="OTHER", ALBUMARTIST="MACE", ISRC="ISRC2", TRACKNUMBER="1", TRACKTOTAL="1", TITLE="C"),
    }

    with patch("scripts.audit_library.FLAC", side_effect=lambda p: audios[Path(p).name]):
        result = audit_library(lib)

    assert result["ok"] is False
    assert result["flacs"] == 3
    assert result["issues"]["dup_isrc_in_folder"] >= 1
    assert result["issues"]["dup_title_in_folder"] >= 1
    assert result["issues"]["duplicate_artist_folders"] == 1
    assert result["issues"]["multi_album_tag"] == 1
    assert result["issues"]["missing_cover"] == 2


def test_audit_clean_library_ok(tmp_path):
    lib = tmp_path / "lib"
    (lib / "Artist" / "Album").mkdir(parents=True)
    (lib / "Artist" / "Album" / "a.flac").write_bytes(b"x")
    audio = MagicMock()
    audio.pictures = [MagicMock(data=b"img")]
    audio.get.side_effect = lambda k, d=None: {
        "ALBUM": ["Album"], "ALBUMARTIST": ["Artist"], "DATE": ["2024-01-01"],
        "UPC": ["123"], "RELEASETYPE": ["album"], "TRACKNUMBER": ["1"],
        "TRACKTOTAL": ["1"], "DISCNUMBER": ["1"], "TITLE": ["Song"],
        "ISRC": ["ISRC1"],
    }.get(k, d)
    with patch("scripts.audit_library.FLAC", return_value=audio):
        result = audit_library(lib)
    assert result["ok"] is True
    assert result["issues"] == {}
