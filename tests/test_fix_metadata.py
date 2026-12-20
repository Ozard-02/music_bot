"""Tests for fix_metadata.py — metadata re-tagging via the SpotiFLAC pipeline."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.fix_metadata import (
    _guess_metadata,
    _is_foreign,
    _majority,
    fix_album_folder,
    fix_library,
)


def _track(
    album="MADAME", title="MAREA", album_artist="Madame", artists="Madame",
    cover_url="", track_number=2, total_tracks=18, album_id="",
    disc_number=1, total_discs=1, isrc="",
):
    from SpotiFLAC.core.models import TrackMetadata

    return TrackMetadata(
        id="trackid",
        title=title,
        artists=artists,
        album=album,
        album_artist=album_artist,
        track_number=track_number,
        total_tracks=total_tracks,
        album_id=album_id,
        disc_number=disc_number,
        total_discs=total_discs,
        isrc=isrc,
        cover_url=cover_url,
    )


class TestGuessMetadata:
    def test_artist_title_filename(self):
        assert _guess_metadata("Madame - BABY.flac") == ("Madame", "BABY")

    def test_no_dash_returns_none(self):
        assert _guess_metadata("track.flac") is None

    def test_empty_parts_returns_none(self):
        assert _guess_metadata("Madame - .flac") is None


class TestMajority:
    def test_picks_most_common(self):
        assert _majority(["MADAME", "MADAME", "OTHER"]) == "MADAME"

    def test_ignores_empties(self):
        assert _majority(["MADAME", "", ""]) == "MADAME"

    def test_all_empty(self):
        assert _majority(["", "", ""]) == ""


class TestIsForeign:
    def test_matches_folder_name(self):
        assert not _is_foreign(_track(album="MADAME"), Path("/x/MADAME"), "MADAME")

    def test_matches_artist_album_folder_name(self):
        folder = Path("/x/Madame - MADAME")
        assert not _is_foreign(_track(album="MADAME"), folder, "MADAME")

    def test_matches_majority_album(self):
        folder = Path("/x/Madame - MADAME")
        assert not _is_foreign(_track(album="MADAME"), folder, "MADAME")

    def test_different_album_is_foreign(self):
        folder = Path("/x/MADAME")
        assert _is_foreign(_track(album="LUNA"), folder, "MADAME")

    def test_different_folder_prefix_still_foreign(self):
        folder = Path("/x/SOME OTHER ALBUM")
        assert _is_foreign(_track(album="LUNA"), folder, "MADAME")


class TestFixAlbumFolder:
    def _make_folder(self, tmp_path: Path, names=None) -> Path:
        folder = tmp_path / "MADAME"
        folder.mkdir()
        for n in names or ["Madame - MAREA.flac", "Madame - CLITO.flac"]:
            (folder / n).write_bytes(b"fake")
        return folder

    def _patch_flac(self, urls=None, tags=None):
        from contextlib import ExitStack, contextmanager

        urls = urls or {}
        tags = tags or {}

        def _fake_flac(path):
            audio = MagicMock()
            name = Path(path).name
            url = urls.get(name)
            extra = tags.get(name) or {}

            def get(tag, default=None):
                if tag in extra:
                    return [extra[tag]]
                if tag in ("URL", "comment") and url:
                    return [url]
                return default

            audio.get.side_effect = get
            return audio

        @contextmanager
        def _stack():
            with ExitStack() as stack:
                stack.enter_context(patch("scripts.fix_metadata.FLAC", side_effect=_fake_flac))
                stack.enter_context(patch("flac_utils.FLAC", side_effect=_fake_flac))
                yield

        return _stack()

    @pytest.mark.asyncio
    async def test_url_track_retags_and_stays(self, tmp_path):
        folder = self._make_folder(tmp_path)
        mock_embed = AsyncMock()

        with self._patch_flac(urls={"Madame - MAREA.flac": "open.spotify.com/track/abc123", "Madame - CLITO.flac": "open.spotify.com/track/clito"}), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(return_value=_track(album="MADAME"))

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 2
        assert res["moved"] == 0
        assert res["failed"] == 0
        assert mock_embed.await_count == 2
        _, kwargs = mock_embed.call_args
        opts = kwargs["opts"]
        assert opts.enrich is True
        assert opts.enrich_providers == ["deezer", "apple", "soundcloud"]
        assert opts.embed_lyrics is False  # default: no lyrics fetch (slow)
        # no file moved
        assert sorted(p.name for p in folder.iterdir()) == [
            "Madame - CLITO.flac", "Madame - MAREA.flac",
        ]

    @pytest.mark.asyncio
    async def test_lyrics_flag_embeds_lyrics(self, tmp_path):
        folder = self._make_folder(tmp_path)
        mock_embed = AsyncMock()

        with self._patch_flac(urls={"Madame - MAREA.flac": "open.spotify.com/track/abc123", "Madame - CLITO.flac": "open.spotify.com/track/clito"}), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(return_value=_track(album="MADAME"))

            res = await fix_album_folder(folder, apply=True, lyrics=True)

        assert res["fixed"] == 2
        _, kwargs = mock_embed.call_args
        assert kwargs["opts"].embed_lyrics is True

    @pytest.mark.asyncio
    async def test_existing_lyrics_preserved_when_not_fetching(self, tmp_path):
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        files: dict = {}

        class FakeFLAC:
            def __init__(self, path):
                self._path = str(path)
                files.setdefault(self._path, {})
                self._tags = files[self._path]

            def get(self, tag, default=None):
                if tag in ("LYRICS", "UNSYNCEDLYRICS"):
                    val = self._tags.get(tag)
                    return [val] if val else default
                return default

            def __setitem__(self, key, value):
                self._tags[key] = value

            def save(self):
                pass

        target = folder / "Madame - MAREA.flac"
        files[str(target)] = {"LYRICS": "old lyric line 1"}

        async def _embed(filepath=None, metadata=None, opts=None, cover_data=None):
            # simulate SpotiFLAC wiping all tags then rewriting without lyrics
            files.get(str(filepath), {}).pop("LYRICS", None)

        with patch("scripts.fix_metadata.FLAC", side_effect=FakeFLAC), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", side_effect=_embed
        ), patch(
            "scripts.fix_metadata.resolve_cover_data", AsyncMock(return_value=None)
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.search_tracks_async = AsyncMock(
                return_value=[_track(album="MADAME")]
            )

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 1
        assert files[str(target)]["LYRICS"] == "old lyric line 1"

    @pytest.mark.asyncio
    async def test_tagless_file_uses_search(self, tmp_path):
        folder = self._make_folder(tmp_path)

        with self._patch_flac(), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", AsyncMock()
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.search_tracks_async = AsyncMock(
                return_value=[_track(album="MADAME", title="Baby")]
            )

            res = await fix_album_folder(folder, apply=True)

        client.search_tracks_async.assert_called()
        assert res["fixed"] == 2
        assert res["skipped"] == 0

    @pytest.mark.asyncio
    async def test_tagless_file_uses_title_hint(self, tmp_path):
        folder = self._make_folder(tmp_path, names=["Articolo 31 - Noi no.flac"])
        wrong = _track(
            album="PROTOMARANZA", title="CHI SE NE FREGA DI NOI",
            album_artist="Articolo 31", artists="Articolo 31",
        )
        right = _track(
            album="Domani smetto", title="Noi no",
            album_artist="Articolo 31", artists="Articolo 31",
        )

        with self._patch_flac(), patch(
            "SpotiFLAC.client.SpotifyMetadataClient"
        ) as client_cls:
            client = client_cls.return_value
            client.search_tracks_async = AsyncMock(return_value=[wrong, right])
            res = await fix_album_folder(folder, apply=False)

        details = " ".join(res["details"])
        assert "Domani smetto" in details
        assert "PROTOMARANZA" not in details

    @pytest.mark.asyncio
    async def test_search_match_is_hydrated_from_album(self, tmp_path):
        """Search results lack album artists/track totals; use the album."""
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        search_hit = _track(
            album="MADAME", title="MAREA",
            album_artist="Madame, Guest", artists="Madame, Guest",
            track_number=0, total_tracks=0, album_id="alb1",
        )
        album_track = _track(
            album="MADAME", title="MAREA",
            album_artist="Madame", artists="Madame, Guest",
            track_number=2, total_tracks=18,
        )
        mock_embed = AsyncMock()

        with self._patch_flac(), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls, patch(
            "scripts.fix_metadata.resolve_cover_data", AsyncMock(return_value=None)
        ):
            client = client_cls.return_value
            client.search_tracks_async = AsyncMock(return_value=[search_hit])
            client.get_album_tracks_async = AsyncMock(
                return_value=({"name": "MADAME"}, [album_track])
            )

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 1
        metadata = mock_embed.call_args.kwargs["metadata"]
        assert metadata.album_artist == "Madame"
        assert metadata.track_number == 2
        assert metadata.total_tracks == 18

    @pytest.mark.asyncio
    async def test_search_without_album_context_is_skipped(self, tmp_path):
        """Never write a search result's track artists as the album artist."""
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        search_hit = _track(
            album="MADAME", title="MAREA",
            album_artist="Madame, Guest", artists="Madame, Guest",
            track_number=0, total_tracks=0, album_id="",
        )
        mock_embed = AsyncMock()

        with self._patch_flac(), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.search_tracks_async = AsyncMock(return_value=[search_hit])

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 0
        assert res["skipped"] == 1
        assert "album context unavailable" in " ".join(res["details"])
        mock_embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deezer_isrc_resolves_full_album_context(self, tmp_path):
        """A fresh Deezer download has no Spotify URL; resolve by ISRC."""
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        track = _track(
            album="MADAME", title="MAREA", album_artist="Madame",
            artists="Madame, Guest", track_number=2, total_tracks=18,
            album_id="302127", isrc="ITDF42100021",
        )
        mock_embed = AsyncMock()

        class FakeFLAC:
            def __init__(self, _path):
                self.tags = {"ISRC": ["ITDF42100021"]}

            def get(self, tag, default=None):
                return self.tags.get(tag, default)

            def __setitem__(self, key, value):
                self.tags[key] = value if isinstance(value, list) else [value]

            def save(self):
                pass

        with patch("scripts.fix_metadata.FLAC", FakeFLAC), patch(
            "flac_utils.FLAC", FakeFLAC
        ), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls, patch(
            "scripts.fix_metadata.fetch_album_id_for_isrc",
            AsyncMock(return_value="302127"),
        ), patch(
            "scripts.fix_metadata.fetch_album_tracks",
            AsyncMock(return_value=[track]),
        ), patch(
            "scripts.fix_metadata.resolve_cover_data", AsyncMock(return_value=None)
        ):
            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 1
        metadata = mock_embed.call_args.kwargs["metadata"]
        assert metadata.album_artist == "Madame"
        assert metadata.track_number == 2
        assert metadata.total_tracks == 18

    @pytest.mark.asyncio
    async def test_mismatched_isrc_is_not_retagged(self, tmp_path):
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        wrong = _track(
            album="MADAME", title="MAREA", isrc="WRONGISRC",
        )
        mock_embed = AsyncMock()

        with self._patch_flac(
            urls={"Madame - MAREA.flac": "open.spotify.com/track/abc123"},
            tags={"Madame - MAREA.flac": {"ISRC": "ITDF42100021"}},
        ), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(return_value=wrong)

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 0
        assert res["skipped"] == 1
        assert "ISRC mismatch" in " ".join(res["details"])
        mock_embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_foreign_file_moved_to_real_album_folder(self, tmp_path):
        folder = self._make_folder(
            tmp_path,
            names=["Madame - MAREA.flac", "Madame - LUNA.flac"],
        )
        urls = {
            "Madame - MAREA.flac": "open.spotify.com/track/marea",
            "Madame - LUNA.flac": "open.spotify.com/track/luna",
        }

        def _side_effect(sid):
            if sid == "luna":
                return _track(album="LUNA", title="LUNA (feat. Gaia)",
                              album_artist="Levante & Gaia")
            return _track(album="MADAME")

        with self._patch_flac(urls=urls), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", AsyncMock()
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(side_effect=_side_effect)

            res = await fix_album_folder(folder, apply=True)

        assert res["moved"] == 1
        luna_dir = tmp_path / "LUNA"
        assert luna_dir.is_dir()
        assert list(luna_dir.iterdir())[0].name.startswith("Madame - LUNA")
        remaining = [p.name for p in folder.iterdir()]
        assert not any(n.startswith("Madame - LUNA") for n in remaining)
        assert len(res["moved_files"]) == 1

    @pytest.mark.asyncio
    async def test_embeds_apple_hd_cover(self, tmp_path):
        """The embedded cover comes from resolve_cover_data (Apple HD,
        else upgraded Spotify) — not the raw Spotify 300x300 URL."""
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        mock_embed = AsyncMock()

        with self._patch_flac(urls={"Madame - MAREA.flac": "open.spotify.com/track/abc123"}), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls, patch(
            "scripts.fix_metadata.resolve_cover_data", AsyncMock(return_value=b"COVERBYTES")
        ) as resolve:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(return_value=_track(
                album="MADAME",
                cover_url="https://i.scdn.co/image/ab67616d00001e02abcdef",
            ))

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 1
        resolve.assert_awaited_once()
        assert mock_embed.call_args.kwargs["cover_data"] == b"COVERBYTES"

    @pytest.mark.asyncio
    async def test_no_cover_skips_fetch_and_retags(self, tmp_path):
        """When resolve_cover_data yields nothing (no Apple match, no Spotify
        cover_url) the track still retags without any cover data."""
        folder = self._make_folder(tmp_path, names=["Madame - MAREA.flac"])
        mock_embed = AsyncMock()

        with self._patch_flac(urls={"Madame - MAREA.flac": "open.spotify.com/track/abc123"}), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls, patch(
            "scripts.fix_metadata.resolve_cover_data", AsyncMock(return_value=None)
        ) as resolve:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(return_value=_track(album="MADAME"))

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 1
        resolve.assert_awaited_once()
        assert mock_embed.call_args.kwargs["cover_data"] is None

    @pytest.mark.asyncio
    async def test_dry_run_does_not_write_or_move(self, tmp_path):
        folder = self._make_folder(tmp_path)
        mock_embed = AsyncMock()

        with self._patch_flac(urls={"Madame - MAREA.flac": "open.spotify.com/track/abc123", "Madame - CLITO.flac": "open.spotify.com/track/clito"}), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", mock_embed
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(return_value=_track(album="MADAME"))

            res = await fix_album_folder(folder, apply=False)

        assert res["fixed"] == 0
        assert res["would_fix"] == 2
        assert res["moved"] == 0
        mock_embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_failure_does_not_abort_run(self, tmp_path):
        folder = self._make_folder(tmp_path)
        urls = {
            "Madame - MAREA.flac": "open.spotify.com/track/marea",
            "Madame - CLITO.flac": "open.spotify.com/track/clito",
        }

        def _side_effect(sid):
            if sid == "clito":
                raise RuntimeError("network down")
            return _track(album="MADAME")

        with self._patch_flac(urls=urls), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", AsyncMock()
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(side_effect=_side_effect)

            res = await fix_album_folder(folder, apply=True)

        assert res["fixed"] == 1
        assert res["failed"] == 1
        assert "Madame - CLITO.flac" in res["failed_files"]


class TestCanonicalAlbumFix:
    @pytest.mark.asyncio
    async def test_moves_to_canonical_artist_album_dedupes_and_uses_one_cover(
        self, tmp_path, monkeypatch
    ):
        lib = tmp_path / "esplor02_Music"
        old = lib / "Rkomi" / "A MEZZ'ORA DA MILANO"
        old.mkdir(parents=True)
        (old / "Rkomi - A MEZZ'ORA DA MILANO.flac").write_bytes(b"single")
        (old / "Rkomi - A MEZZ'ORA DA MILANO dup.flac").write_bytes(b"dupe")
        (old / "Rkomi - BASTARDI DI MILANO.flac").write_bytes(b"track3")
        cfg = {
            "output_dir": str(lib),
            "filename_format": "{artist} - {title}",
            "first_artist_only": True,
            "use_artist_subfolders": True,
            "use_album_subfolders": True,
        }
        tracks = [
            _track(album="A MILANO", title="A MEZZ'ORA DA MILANO", album_artist="Rkomi",
                   artists="Rkomi", track_number=7, total_tracks=9, isrc="ITUM72601026"),
            _track(album="A MILANO", title="BASTARDI DI MILANO", album_artist="Rkomi",
                   artists="Rkomi", track_number=3, total_tracks=9, isrc="ITUM72601234"),
        ]
        album = {"id": 1143710801, "title": "A MILANO", "artist": {"name": "Rkomi"}}
        tags = {
            "Rkomi - A MEZZ'ORA DA MILANO.flac": {"ISRC": "ITUM72601026", "ALBUM": "A MILANO", "ALBUMARTIST": "Rkomi"},
            "Rkomi - A MEZZ'ORA DA MILANO dup.flac": {"ISRC": "ITUM72601026", "ALBUM": "A MILANO", "ALBUMARTIST": "Rkomi"},
            "Rkomi - BASTARDI DI MILANO.flac": {"ISRC": "ITUM72601234", "ALBUM": "A MILANO", "ALBUMARTIST": "Rkomi"},
        }
        embeds = []
        covers = []

        async def fake_embed(filepath=None, metadata=None, opts=None, cover_data=None):
            embeds.append((Path(filepath).name, metadata.album, opts.enrich_providers, cover_data))

        monkeypatch.setattr(
            "scripts.fix_metadata.resolve_canonical_album",
            AsyncMock(return_value=(album, tracks)),
        )
        monkeypatch.setattr("scripts.fix_metadata.resolve_cover_data", AsyncMock(return_value=b"cover"))
        monkeypatch.setattr("scripts.fix_metadata.embed_cover", lambda fpath, data: covers.append(data))
        monkeypatch.setattr("scripts.fix_metadata.retag_core_tags", lambda fpath, track: True)
        monkeypatch.setattr("scripts.fix_metadata._read_lyrics", lambda path: "")
        monkeypatch.setattr(
            "scripts.fix_metadata._read_tag",
            lambda path, tag: tags.get(Path(path).name, {}).get(tag, ""),
        )
        monkeypatch.setattr("SpotiFLAC.core.tagger.embed_metadata_async", fake_embed)

        res = await fix_album_folder(
            old, apply=True, cfg=cfg, library_root=lib,
            backup_root=tmp_path / "backup",
        )

        assert res["fixed"] == 3
        assert res["deduped"] == 1
        assert res["moved"] == 2
        dest = lib / "Rkomi" / "A MILANO"
        assert sorted(p.name for p in dest.glob("*.flac")) == [
            "Rkomi - A MEZZ'ORA DA MILANO.flac",
            "Rkomi - BASTARDI DI MILANO.flac",
        ]
        assert not old.exists()
        assert len(list((tmp_path / "backup").rglob("*.flac"))) == 1
        assert sorted(covers) == [b"cover", b"cover", b"cover"]
        assert all(e[2] == ["deezer", "apple", "soundcloud"] for e in embeds)
        assert all(e[3] == b"cover" for e in embeds)


class TestFixLibrary:
    @pytest.mark.asyncio
    async def test_walks_album_folders(self, tmp_path):
        lib = tmp_path / "Albums"
        (lib / "MADAME").mkdir(parents=True)
        (lib / "MADAME" / "a.flac").write_bytes(b"fake")
        (lib / "MADAME" / "b.flac").write_bytes(b"fake")
        (lib / "DISINCANTO").mkdir()
        (lib / "DISINCANTO" / "c.flac").write_bytes(b"fake")
        # non-music dirs are ignored
        (lib / "covers").mkdir()

        def _fake_flac(path):
            audio = MagicMock()
            name = Path(path).name
            sid = "disincanto" if name == "c.flac" else "madame"

            def get(tag, default=None):
                if tag in ("URL", "comment"):
                    return [f"open.spotify.com/track/{sid}"]
                return [""]

            audio.get.side_effect = get
            return audio

        def _side_effect(sid):
            album = "DISINCANTO" if sid == "disincanto" else "MADAME"
            return _track(album=album)

        with patch("scripts.fix_metadata.FLAC", side_effect=_fake_flac), patch(
            "flac_utils.FLAC", side_effect=_fake_flac
        ), patch(
            "SpotiFLAC.core.tagger.embed_metadata_async", AsyncMock()
        ), patch("SpotiFLAC.client.SpotifyMetadataClient") as client_cls:
            client = client_cls.return_value
            client.get_track_async = AsyncMock(side_effect=_side_effect)

            res = await fix_library(lib, apply=True)

        assert res["folders"] == 2
        assert res["total"] == 3
        assert res["fixed"] == 3
        assert res["moved"] == 0

    @pytest.mark.asyncio
    async def test_folder_failure_does_not_abort_library(self, tmp_path, monkeypatch):
        """One bad folder must not lose the aggregate result the bot reads."""
        lib = tmp_path / "Albums"
        for name in ("GOOD", "BAD"):
            (lib / name).mkdir(parents=True)
            (lib / name / "a.flac").write_bytes(b"fake")

        async def _fake_fix(folder, **kwargs):
            if folder.name == "BAD":
                raise RuntimeError("boom")
            return {"total": 1, "fixed": 1, "moved": 0, "failed": 0, "skipped": 0,
                    "would_fix": 0, "details": [], "moved_files": [], "failed_files": []}

        monkeypatch.setattr("scripts.fix_metadata.fix_album_folder", _fake_fix)

        res = await fix_library(lib, apply=True)

        assert res["folders"] == 2
        assert res["fixed"] == 1
        assert res["failed"] == 1
        assert any("BAD" in f for f in res["failed_files"])
        assert "error" not in res

    @pytest.mark.asyncio
    async def test_folders_run_in_parallel_with_bounded_concurrency(self, tmp_path, monkeypatch):
        lib = tmp_path / "Albums"
        for i in range(4):
            (lib / f"A{i}").mkdir(parents=True)
            (lib / f"A{i}" / "a.flac").write_bytes(b"fake")

        active = 0
        peak = 0

        async def _fake_fix(folder, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return {"total": 1, "fixed": 1, "moved": 0, "failed": 0, "skipped": 0,
                    "would_fix": 0, "details": [], "moved_files": [], "failed_files": []}

        monkeypatch.setattr("scripts.fix_metadata.fix_album_folder", _fake_fix)
        monkeypatch.setattr("scripts.fix_metadata.reset_progress_manager", lambda: None)

        res = await fix_library(lib, apply=True, max_folders=2)

        assert res["folders"] == 4
        assert res["fixed"] == 4
        assert peak == 2  # parallel, but never above max_folders

    @pytest.mark.asyncio
    async def test_aggregate_lists_are_capped_counts_stay_exact(self, tmp_path, monkeypatch):
        """A whole-library scan must not build an unbounded result payload."""
        lib = tmp_path / "Albums"
        (lib / "GOOD").mkdir(parents=True)
        (lib / "GOOD" / "a.flac").write_bytes(b"fake")

        async def _fake_fix(folder, **kwargs):
            return {
                "total": 5, "fixed": 5, "moved": 0, "failed": 0, "skipped": 0,
                "would_fix": 0,
                "details": [f"OK {i}" for i in range(5)],
                "moved_files": [f"moved {i}" for i in range(5)],
                "failed_files": [f"failed {i}" for i in range(5)],
            }

        monkeypatch.setattr("scripts.fix_metadata.fix_album_folder", _fake_fix)
        monkeypatch.setattr("scripts.fix_metadata._MAX_AGG_LIST", 3)

        res = await fix_library(lib, apply=True)

        assert res["fixed"] == 5
        assert res["details"] == ["OK 2", "OK 3", "OK 4"]
        assert res["moved_files"] == ["moved 2", "moved 3", "moved 4"]
        assert res["failed_files"] == ["failed 2", "failed 3", "failed 4"]
