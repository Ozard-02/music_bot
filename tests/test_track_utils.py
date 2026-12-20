"""Tests for path helpers in track_utils."""

from track_utils import prune_empty_parents


def test_prunes_empty_ancestors_inside_root(tmp_path):
    root = tmp_path / "root"
    flac = root / "Artist" / "Album" / "track.flac"
    flac.parent.mkdir(parents=True)
    flac.write_bytes(b"")
    flac.unlink()  # as after a failed download / moved file

    prune_empty_parents(flac, root)

    assert not (root / "Artist" / "Album").exists()
    assert not (root / "Artist").exists()
    assert root.exists()


def test_never_prunes_outside_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside" / "sub" / "track.flac"
    outside.parent.mkdir(parents=True)

    prune_empty_parents(outside, root)

    # Even though the outside folders are empty, they must survive: the path
    # does not belong to root.
    assert (tmp_path / "outside" / "sub").exists()
    assert (tmp_path / "outside").exists()


def test_track_relative_path_reuses_existing_case_equivalent_artist_and_album(tmp_path):
    from SpotiFLAC.core.models import TrackMetadata
    from track_utils import track_relative_path

    (tmp_path / "Mace" / "SANGHA").mkdir(parents=True)
    cfg = {
        "output_dir": str(tmp_path),
        "filename_format": "{artist} - {title}",
        "first_artist_only": True,
    }
    track = TrackMetadata(
        id="t1", title="Marika", artists="MACE", album="SANGHA",
        album_artist="MACE", first_artist="MACE", first_album_artist="MACE",
        track_number=1, total_tracks=1,
    )
    assert track_relative_path(track, cfg) == "Mace/SANGHA/MACE - Marika.flac"


def test_track_relative_path_reuses_existing_album_case_variant(tmp_path):
    from SpotiFLAC.core.models import TrackMetadata
    from track_utils import track_relative_path

    (tmp_path / "Mace" / "SANGHA").mkdir(parents=True)
    cfg = {
        "output_dir": str(tmp_path),
        "filename_format": "{artist} - {title}",
        "first_artist_only": True,
    }
    track = TrackMetadata(
        id="t1", title="Marika", artists="Mace", album="Sangha",
        album_artist="Mace", first_artist="Mace", first_album_artist="Mace",
        track_number=1, total_tracks=1,
    )
    assert track_relative_path(track, cfg) == "Mace/SANGHA/Mace - Marika.flac"
