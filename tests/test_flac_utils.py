"""Tests for flac_utils.py — cover resolution (Spotify baseline, Apple/Deezer HD gated by similarity)."""

import io

import pytest
from PIL import Image
from unittest.mock import AsyncMock, patch

from flac_utils import (
    _images_similar,
    get_spotify_id_from_file,
    get_track_id_from_file,
    upgrade_apple_cover,
    upgrade_cover_url,
)


def test_upgrade_apple_cover_defaults_to_3000():
    url = "https://x/100x100bb.jpg"
    assert upgrade_apple_cover(url) == "https://x/3000x3000bb.jpg"


def test_upgrade_apple_cover_custom_size():
    url = "https://x/100x100bb.jpg"
    assert upgrade_apple_cover(url, "2000x2000") == "https://x/2000x2000bb.jpg"


def test_upgrade_cover_url_bumps_300_to_640():
    url = "https://i.scdn.co/image/ab67616d00001e02abcdef"
    assert "b273" in upgrade_cover_url(url)
    assert "1e02" not in upgrade_cover_url(url)


class _FakeFlac:
    def __init__(self, url: str):
        self._url = url

    def get(self, tag, default):
        return [self._url] if tag == "URL" else default


def test_get_track_id_from_file_reads_spotify_and_deezer(monkeypatch):
    monkeypatch.setattr(
        "flac_utils.FLAC",
        lambda _path: _FakeFlac("https://open.spotify.com/track/abc123"),
    )
    assert get_spotify_id_from_file("x") == "abc123"
    assert get_track_id_from_file("x") == "abc123"

    monkeypatch.setattr(
        "flac_utils.FLAC",
        lambda _path: _FakeFlac("https://www.deezer.com/track/3135553"),
    )
    assert get_spotify_id_from_file("x") is None
    assert get_track_id_from_file("x") == "deezer-3135553"


def _jpeg(color, size=600):
    buf = io.BytesIO()
    Image.new("RGB", (size, size), color).save(buf, "JPEG")
    return buf.getvalue()


_BASELINE = _jpeg((20, 80, 160))            # Spotify album art (640x640 stand-in)
_SAME_HD = _jpeg((20, 80, 160), size=3000)  # same artwork, higher res
_SAME_SMALL = _jpeg((20, 80, 160), size=300)  # same artwork, smaller
_OTHER = _jpeg((200, 30, 30), size=3000)    # different artwork (single-art)


class TestImagesSimilar:
    def test_same_artwork_detected(self):
        assert _images_similar(_BASELINE, _SAME_HD)

    def test_different_artwork_rejected(self):
        assert not _images_similar(_BASELINE, _OTHER)

    def test_garbage_rejected(self):
        assert not _images_similar(b"not a jpeg", _BASELINE)


def _track(title="MAREA", artist="Madame", isrc="", cover_url="https://i.scdn.co/image/ab67616d00001e02abcdef"):
    t = type("T", (), {
        "title": title,
        "first_artist": artist,
        "isrc": isrc,
        "cover_url": cover_url,
    })()
    return t


def _patch_sources(apple_url="", deezer_url=""):
    """Patch enrichment so Apple/Deezer return the given HD URLs."""
    def _enriched(url):
        return type("E", (), {"cover_url_hd": url})()

    apple = AsyncMock(return_value=_enriched(apple_url))
    deezer = AsyncMock(return_value=_enriched(deezer_url))
    return (
        patch("SpotiFLAC.core.metadata_enrichment.enrich_metadata_async", new=apple),
        patch("SpotiFLAC.core.metadata_enrichment._deezer_fetch_async", new=deezer),
    )


def _fetch_map(url_to_bytes):
    async def _fetch(url, timeout=10):
        for prefix, data in url_to_bytes:
            if prefix in url:
                return data
        return None
    return patch("flac_utils._fetch_bytes", new=AsyncMock(side_effect=_fetch))


class TestResolveCoverData:
    @pytest.mark.asyncio
    async def test_same_artwork_hd_candidate_upgrades_spotify(self):
        from flac_utils import resolve_cover_data

        p1, p2 = _patch_sources(apple_url="https://x/100x100bb.jpg")
        fetch = _fetch_map([("3000x3000", _SAME_HD), ("b273", _BASELINE)])
        with p1, p2, fetch:
            data = await resolve_cover_data(_track(isrc="ISRC0001"))

        assert data == _SAME_HD

    @pytest.mark.asyncio
    async def test_different_artwork_candidate_rejected_keeps_spotify(self):
        from flac_utils import resolve_cover_data

        p1, p2 = _patch_sources(apple_url="https://x/100x100bb.jpg")
        fetch = _fetch_map([("3000x3000", _OTHER), ("b273", _BASELINE)])
        with p1, p2, fetch:
            data = await resolve_cover_data(_track(isrc="ISRC0001"))

        assert data == _BASELINE

    @pytest.mark.asyncio
    async def test_smaller_same_artwork_candidate_rejected(self):
        """HD is only used when it beats the Spotify baseline in resolution."""
        from flac_utils import resolve_cover_data

        p1, p2 = _patch_sources(apple_url="https://x/100x100bb.jpg")
        fetch = _fetch_map([("3000x3000", _SAME_SMALL), ("b273", _BASELINE)])
        with p1, p2, fetch:
            data = await resolve_cover_data(_track(isrc="ISRC0001"))

        assert data == _BASELINE

    @pytest.mark.asyncio
    async def test_deezer_hd_used_when_apple_is_wrong_artwork(self):
        """Apple returns single-art (different image); Deezer's 1000x1000 album art wins."""
        from flac_utils import resolve_cover_data

        p1, p2 = _patch_sources(
            apple_url="https://x/100x100bb.jpg",
            deezer_url="https://y/cover_xl.jpg",
        )
        fetch = _fetch_map(
            [("3000x3000", _OTHER), ("cover_xl", _SAME_HD), ("b273", _BASELINE)]
        )
        with p1, p2, fetch:
            data = await resolve_cover_data(_track(isrc="ISRC0001"))

        assert data == _SAME_HD

    @pytest.mark.asyncio
    async def test_none_when_everything_fails(self):
        from flac_utils import resolve_cover_data

        p1, p2 = _patch_sources()
        with p1, p2, _fetch_map([]):
            assert await resolve_cover_data(_track()) is None


class _FakeAudio:
    """Minimal stand-in for mutagen's FLAC used by read_lrc/write paths."""

    def __init__(self, tags: dict[str, str]):
        self._tags = tags

    def get(self, tag, default=None):
        val = self._tags.get(tag)
        return [val] if val else default


class _RetagAudio:
    def __init__(self, tags=None):
        self.tags = {k: list(v) for k, v in (tags or {}).items()}
        self.saved = False

    def get(self, tag, default=None):
        return self.tags.get(tag, default)

    def __setitem__(self, key, value):
        self.tags[key] = value if isinstance(value, list) else [value]

    def save(self):
        self.saved = True


def _retag_track(**kwargs):
    values = {
        "album": "MM Vol. 4",
        "album_artist": "MadMan",
        "album_artist_names": ["MadMan"],
        "track_number": 11,
        "total_tracks": 16,
        "disc_number": 1,
        "total_discs": 1,
        "release_date": "2021-11-12",
        "isrc": "ITDF42100021",
    }
    values.update(kwargs)
    return type("T", (), values)()


class TestRetagCoreTags:
    def test_correct_tags_are_left_alone(self, monkeypatch):
        from flac_utils import retag_core_tags

        audio = _RetagAudio({
            "ALBUM": ["MM Vol. 4"],
            "ALBUMARTIST": ["MadMan"],
            "TRACKNUMBER": ["11"],
            "TRACKTOTAL": ["16"],
            "DISCNUMBER": ["1"],
            "DATE": ["2021-11-12"],
            "ISRC": ["ITDF42100021"],
        })
        monkeypatch.setattr("flac_utils.FLAC", lambda _p: audio)
        assert retag_core_tags("x.flac", _retag_track()) is False
        assert audio.saved is False

    def test_wrong_album_artist_and_number_are_replaced(self, monkeypatch):
        from flac_utils import retag_core_tags

        audio = _RetagAudio({
            "ALBUM": ["MM Vol. 4"],
            "ALBUMARTIST": ["MadMan", "Ivan"],
            "TRACKNUMBER": ["1"],
            "TRACKTOTAL": ["16"],
            "DATE": ["2021-11-26"],
            "ISRC": ["ITDF42100021"],
        })
        monkeypatch.setattr("flac_utils.FLAC", lambda _p: audio)
        assert retag_core_tags("x.flac", _retag_track()) is True
        assert audio.tags["ALBUMARTIST"] == ["MadMan"]
        assert audio.tags["TRACKNUMBER"] == ["11"]
        assert audio.tags["DATE"] == ["2021-11-12"]
        assert audio.saved is True

    def test_comma_name_stays_one_album_artist(self, monkeypatch):
        from flac_utils import retag_core_tags

        audio = _RetagAudio({"ALBUMARTIST": ["Tyler", "The Creator"]})
        monkeypatch.setattr("flac_utils.FLAC", lambda _p: audio)
        track = _retag_track(
            album_artist="Tyler, The Creator",
            album_artist_names=["Tyler, The Creator"],
        )
        assert retag_core_tags("x.flac", track) is True
        assert audio.tags["ALBUMARTIST"] == ["Tyler, The Creator"]


class TestReadLrc:
    LRC = "[01:23.45]hello world\n[02:30.00]bye"
    PLAIN = "just some words\nno timestamps here"

    def test_returns_synced_from_lyrics_tag(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "flac_utils.FLAC", lambda p: _FakeAudio({"LYRICS": self.LRC})
        )
        from flac_utils import read_lrc
        assert read_lrc(tmp_path / "x.flac") == self.LRC

    def test_falls_through_to_unsyncedlyrics(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "flac_utils.FLAC", lambda p: _FakeAudio({"UNSYNCEDLYRICS": self.LRC})
        )
        from flac_utils import read_lrc
        assert read_lrc(tmp_path / "x.flac") == self.LRC

    def test_returns_none_for_plain_lyrics(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "flac_utils.FLAC", lambda p: _FakeAudio({"LYRICS": self.PLAIN})
        )
        from flac_utils import read_lrc
        assert read_lrc(tmp_path / "x.flac") is None

    def test_returns_none_when_no_tag(self, tmp_path, monkeypatch):
        monkeypatch.setattr("flac_utils.FLAC", lambda p: _FakeAudio({}))
        from flac_utils import read_lrc
        assert read_lrc(tmp_path / "x.flac") is None

    def test_returns_none_on_unreadable_file(self, tmp_path, monkeypatch):
        def _raise(_p):
            raise KeyError("nope")
        monkeypatch.setattr("flac_utils.FLAC", _raise)
        from flac_utils import read_lrc
        assert read_lrc(tmp_path / "missing.flac") is None

    @pytest.mark.parametrize("lrc", [
        "[01:23]hello",
        "[01:23:45.678]hello",
        "[1:23:45.6]hello",
    ])
    def test_accepts_lrc_timestamp_variants(self, tmp_path, monkeypatch, lrc):
        monkeypatch.setattr("flac_utils.FLAC", lambda p: _FakeAudio({"LYRICS": lrc}))
        from flac_utils import read_lrc
        assert read_lrc(tmp_path / "x.flac") == lrc


class TestWriteLrcSidecar:
    def test_writes_sidecar(self, tmp_path):
        from flac_utils import write_lrc_sidecar
        fpath = tmp_path / "Artist - Title.flac"
        fpath.touch()
        write_lrc_sidecar(fpath, "[01:23.45]line one\n[02:30.00]line two")
        sidecar = tmp_path / "Artist - Title.lrc"
        assert sidecar.exists()
        text = sidecar.read_text(encoding="utf-8")
        assert "[01:23.45]line one" in text
        assert text.endswith("\n")

    def test_no_sidecar_for_empty(self, tmp_path):
        from flac_utils import write_lrc_sidecar
        fpath = tmp_path / "t.flac"
        fpath.touch()
        write_lrc_sidecar(fpath, "")
        assert not (tmp_path / "t.lrc").exists()