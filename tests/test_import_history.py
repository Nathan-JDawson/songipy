import json
import zipfile
from pathlib import Path

import pytest

from app.db import Database, all_listens_ordered, create_schema, upsert_listens
from app.import_history import import_export, iter_export_rows, parse_export
from app.poll import item_to_row


def _write(directory: Path, name: str, entries: list[dict]) -> None:
    (directory / name).write_text(json.dumps(entries), encoding="utf-8")


def test_parses_current_format(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "Streaming_History_Audio_2026.json",
        [
            {
                "ts": "2026-09-14T12:30:45.000Z",
                "ms_played": 60000,
                "spotify_track_uri": "spotify:track:1",
                "master_metadata_track_name": "Song",
                "master_metadata_album_artist_name": "Artist",
                "master_metadata_album_album_name": "Album",
                "context": "spotify:playlist:abc",
                "skipped": False,
            }
        ],
    )

    rows = parse_export(tmp_path)

    assert rows == [
        {
            "played_at": "2026-09-14T12:30:45.000Z",
            "track_uri": "spotify:track:1",
            "track_name": "Song",
            "artist_name": "Artist",
            "album_name": "Album",
            "context_uri": "spotify:playlist:abc",
            "ms_played": 60000,
            "skipped": 0,
        }
    ]


def test_legacy_rows_without_track_uri_are_skipped(tmp_path: Path) -> None:
    # Only 2023+ exports (with spotify_track_uri) are supported; the old format
    # has no usable identity and is silently skipped.
    _write(
        tmp_path,
        "StreamingHistory_music_0.json",
        [
            {
                "ts": "2020-01-01T00:00:00Z",
                "msPlayed": 45000,
                "trackName": "Old Song",
                "artistName": "Old Artist",
                "albumName": "Old Album",
            }
        ],
    )

    assert parse_export(tmp_path) == []
    assert list(iter_export_rows(tmp_path)) == []

    database = Database("sqlite:///:memory:")
    create_schema(database)

    assert import_export(tmp_path, database) == 0


def test_import_export_reads_zip_in_batches(tmp_path: Path) -> None:
    entries = [
        {
            "ts": f"2026-09-14T12:0{i}:00Z",
            "ms_played": 60000,
            "spotify_track_uri": f"spotify:track:{i}",
            "master_metadata_track_name": f"Song {i}",
            "master_metadata_album_artist_name": "Artist",
            "master_metadata_album_album_name": "Album",
        }
        for i in range(3)
    ]
    archive_path = tmp_path / "export.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "Spotify Extended Streaming History/Streaming_History_Audio_2026.json",
            json.dumps(entries),
        )

    database = Database("sqlite:///:memory:")
    create_schema(database)

    assert import_export(archive_path, database, batch_size=2) == 3
    rows = all_listens_ordered(database)
    assert [row["track_uri"] for row in rows] == [f"spotify:track:{i}" for i in range(3)]
    # Timestamps from the export are normalized to the canonical format.
    assert rows[0]["played_at"] == "2026-09-14T12:00:00.000Z"


def test_poll_and_import_dedupe_on_canonical_played_at(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "Streaming_History_Audio_2026.json",
        [
            {
                "ts": "2026-09-14T12:30:45+00:00",
                "ms_played": 60000,
                "spotify_track_uri": "spotify:track:1",
                "master_metadata_track_name": "Song",
                "master_metadata_album_artist_name": "Artist",
                "master_metadata_album_album_name": "Album",
            }
        ],
    )
    database = Database("sqlite:///:memory:")
    create_schema(database)

    assert import_export(tmp_path, database) == 1

    item = {
        "played_at": "2026-09-14T12:30:45Z",
        "track": {
            "uri": "spotify:track:1",
            "name": "Song",
            "artists": [{"name": "Artist"}],
            "album": {"name": "Album"},
        },
    }
    # The poll producer renders the same instant identically, so the
    # (played_at, track_uri) key dedupes instead of inserting a second row.
    assert item_to_row(item)["played_at"] == "2026-09-14T12:30:45.000Z"
    assert upsert_listens(database, [item_to_row(item)]) == 0
    assert len(all_listens_ordered(database)) == 1


def test_filters_short_and_skipped_plays(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "Streaming_History_Audio_2026.json",
        [
            {
                "ts": "2026-09-14T12:00:00.000Z",
                "ms_played": 10000,
                "spotify_track_uri": "spotify:track:short",
                "master_metadata_track_name": "Short",
            },
            {
                "ts": "2026-09-14T12:01:00.000Z",
                "ms_played": 60000,
                "spotify_track_uri": "spotify:track:skipped",
                "master_metadata_track_name": "Skipped",
                "skipped": True,
            },
            {
                "ts": "2026-09-14T12:02:00.000Z",
                "ms_played": 60000,
                "spotify_track_uri": "spotify:track:kept",
                "master_metadata_track_name": "Kept",
            },
            {
                "ms_played": 60000,
                "spotify_track_uri": "spotify:track:no-ts",
                "master_metadata_track_name": "No timestamp",
            },
        ],
    )

    rows = parse_export(tmp_path)

    assert [row["track_uri"] for row in rows] == ["spotify:track:kept"]


def test_parse_export_missing_path(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        parse_export(tmp_path / "does-not-exist")
