# Metadata & the "split album" problem

## The problem

In Navidrome (and other tag-based servers), one album sometimes shows up as
several releases with the **same album name**. Symptom: open an artist and see
`MADAME`, `MADAME`, `MADAME` — or `MM Vol. 4` once per featured artist.

Navidrome groups songs into an album by `(album name, album artist)` and uses
`MUSICBRAINZ_ALBUMID` to tell releases apart. A missing MusicBrainz ID is not a
problem by itself; a wrong `ALBUMARTIST` is: every distinct value makes another
album.

## Root causes found so far

- **MusicBrainz IDs from Qobuz enrichment** (older downloads). They are often
  wrong — e.g. a track tagged with the MB ID of a Various-Artists compilation
  instead of the artist's own album.
- **`/fixmetadata`'s Spotify search fallback** (2026-11-29). For a file with no
  Spotify URL it searched Spotify and used the result as album metadata. Search
  returns the *track* artists in `album_artist`, `track_number=0`,
  `total_tracks=0` and no release date. The tagger then wrote `TRACKNUMBER=1`
  and let enrichment fill `DATE`/`TRACKTOTAL` from whatever release it found.
  This split `MM Vol. 4` into one album per featured artist, with dates from
  2016/2018 and totals of 8/10/16.
- **Comma names.** `TrackMetadata.artists`/`album_artist` are joined with
  `", "`. Without the real name list, the tagger split "Tyler, The Creator"
  into two artists (`Tyler` + `The Creator`). The Deezer path now supplies
  `artist_names`/`album_artist_names`, so tag writers keep the names whole.
- **Tagless files** — no tags at all (empty/`Lavf`-only Vorbis comment) shows
  up as "Unknown album".
- **Overlapping Navidrome libraries.** Two libraries rooted at `/music` and
  `/music/Espo02_Music` index the same files twice, so every album/artist
  appears twice. Libraries must point at disjoint roots.

## How metadata is managed now

The download path writes album context, never track-level guesses:

- Deezer links: `deezer_meta.py` reads the album detail (album artist, track
  position, total tracks, album release date) and passes the real artist name
  lists to SpotiFLAC's tagger.
- Spotify links: SpotiFLAC's album/track metadata already carries the album
  artist and positions; `fix_metadata` hydrates a single-track result from
  `get_album_tracks_async()` so it cannot write track artists as album artists.

`/fixmetadata` resolves in this order:

1. Spotify URL → track metadata, then album hydration (album artist, track
   number, totals, date).
2. ISRC → Deezer track → album detail (for fresh Deezer downloads with no
   Spotify URL).
3. Deezer URL → track/album metadata.
4. Spotify search **only as a last resort**, then album hydration; if the album
   context cannot be found, the file is skipped. It never writes a search
   result's track-level fields as album metadata.
5. An ISRC mismatch between the file and the resolved track skips the file.

When a file already exists on disk, the download pre-check now verifies the
core tags (`ALBUM`, `ALBUMARTIST`, `TRACKNUMBER`, `TRACKTOTAL`, `ISRC`, ...)
and rewrites only the wrong ones in place. Re-adding an album therefore heals
bad tags without downloading the audio again. Playlist downloads skip this
step because their per-track album context is weaker.

Fresh downloads no-op the MusicBrainz lookup at download time
(`spotiflac_patch._patch_musicbrainz`), so new tracks never get bogus
`MUSICBRAINZ_*` IDs.

## In the rewrite

`/fixmetadata` and `/mkplaylist` run as **subprocess-triggered commands**: the
parent spawns `download_job.py` with a `cmd` mode (not a download) so the
SpotiFLAC import cost never lands in the parent. Same JSON-lines protocol; the
`result` event carries the command's outcome. CLI entry points in `scripts/`
remain for manual runs.
