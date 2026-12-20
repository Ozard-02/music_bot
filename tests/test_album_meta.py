"""Tests for Deezer album hydration (subprocess-only album metadata guard)."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from album_meta import hydrate_tracks_from_deezer, resolve_canonical_album
from SpotiFLAC.core.models import TrackMetadata


def _t(title="Song", album="Album", artist="Artist", isrc="ISRC1", date="2024-01-01", cover="cover-old"):
    return TrackMetadata(
        id="sp-" + title, title=title, artists=artist, album=album,
        album_artist=artist, isrc=isrc, release_date=date, cover_url=cover,
        track_number=1, total_tracks=1,
    )


class _FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


@pytest.mark.asyncio
async def test_resolve_canonical_album_prefers_latest_matching_edition(monkeypatch):
    old = _t("Song", "ALBUM", "Artist", "ISRC1", date="2024-01-01")
    old2 = _t("Song 2", "ALBUM", "Artist", "ISRC2", date="2024-01-01")
    new = _t("Song", "ALBUM", "Artist", "ISRC1", date="2025-06-01")
    bundles = {
        "1": ({"id": 1, "title": "ALBUM", "artist": {"name": "Artist"}, "release_date": "2024-01-01"}, [old, old2]),
        "2": ({"id": 2, "title": "ALBUM", "artist": {"name": "Artist"}, "release_date": "2025-06-01"}, [new]),
    }

    async def fake_bundle(client, aid):
        return bundles[aid]

    monkeypatch.setattr("album_meta._client", lambda timeout=15: _FakeClient())
    monkeypatch.setattr("album_meta._album_bundle", fake_bundle)
    monkeypatch.setattr("album_meta._album_candidates", AsyncMock(return_value=["1", "2"]))

    found = await resolve_canonical_album(["ISRC1", "ISRC2"], "ALBUM", "Artist")

    assert found is not None
    album, tracks = found
    assert album["id"] == 2
    assert [t.isrc for t in tracks] == ["ISRC1"]


@pytest.mark.asyncio
async def test_resolve_canonical_album_returns_none_without_confident_match(monkeypatch):
    monkeypatch.setattr("album_meta._client", lambda timeout=15: _FakeClient())
    monkeypatch.setattr("album_meta._album_bundle", AsyncMock(return_value=(
        {"id": 1, "title": "OTHER", "artist": {"name": "Someone"}, "release_date": "2024-01-01"},
        [_t(isrc="NOPE")],
    )))
    monkeypatch.setattr("album_meta._album_candidates", AsyncMock(return_value=["1"]))
    assert await resolve_canonical_album(["ISRC1"], "ALBUM", "Artist") is None


@pytest.mark.asyncio
async def test_hydrate_tracks_replaces_with_deezer_metadata():
    original = [_t("Song A", "ALBUM", "Artist", "ISRC1"), _t("Song B", "ALBUM", "Artist", "ISRC2")]
    dz = [_t("Song A", "ALBUM", "Artist", "ISRC1", cover="cover-deezer"),
          _t("Song B", "ALBUM", "Artist", "ISRC2", cover="cover-deezer")]
    with patch("album_meta.resolve_canonical_album", AsyncMock(return_value=(
        {"id": 9, "title": "ALBUM", "artist": {"name": "Artist"}}, dz,
    ))) as resolve:
        hydrated = await hydrate_tracks_from_deezer(original)

    assert resolve.await_count == 1
    assert [t.cover_url for t in hydrated] == ["cover-deezer", "cover-deezer"]
    assert hydrated[0] is not original[0]


@pytest.mark.asyncio
async def test_hydrate_tracks_falls_back_to_same_object_list():
    original = [_t("Song", "ALBUM", "Artist", "ISRC1")]
    with patch("album_meta.resolve_canonical_album", AsyncMock(return_value=None)):
        hydrated = await hydrate_tracks_from_deezer(original)
    assert hydrated is original
