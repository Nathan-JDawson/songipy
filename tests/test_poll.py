from app import api as api_module
from app.db import Database, all_listens_ordered, create_schema
from app.poll import item_to_row, poll_recent


def test_item_to_row_maps_recently_played_item() -> None:
    item = {
        "played_at": "2026-09-14T12:30:45.000Z",
        "track": {
            "uri": "spotify:track:1",
            "name": "Song",
            "artists": [{"name": "Artist One"}, {"name": "Artist Two"}],
            "album": {"name": "Album"},
        },
        "context": {"uri": "spotify:playlist:abc"},
    }

    row = item_to_row(item)

    assert row == {
        "played_at": "2026-09-14T12:30:45.000Z",
        "track_uri": "spotify:track:1",
        "track_name": "Song",
        "artist_name": "Artist One, Artist Two",
        "album_name": "Album",
        "context_uri": "spotify:playlist:abc",
        "ms_played": None,
        "skipped": None,
    }


def test_item_to_row_without_context() -> None:
    item = {
        "played_at": "2026-09-14T12:30:45.000Z",
        "track": {
            "uri": "spotify:track:2",
            "name": "Another",
            "artists": [],
            "album": {},
        },
    }

    row = item_to_row(item)

    assert row["context_uri"] is None
    assert row["artist_name"] == ""
    assert row["album_name"] is None


def test_item_to_row_normalizes_played_at() -> None:
    item = {
        "played_at": "2026-09-14T12:30:45Z",
        "track": {"uri": "spotify:track:3", "artists": [], "album": {}},
    }

    assert item_to_row(item)["played_at"] == "2026-09-14T12:30:45.000Z"


class _RecentSpotify:
    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.calls: list[int] = []

    def current_user_recently_played(self, limit: int = 50) -> dict:
        self.calls.append(limit)
        return {"items": self.items}


def _recent_item(played_at: str) -> dict:
    return {
        "played_at": played_at,
        "track": {
            "uri": "spotify:track:1",
            "name": "Song",
            "artists": [{"name": "Artist"}],
            "album": {"name": "Album"},
        },
    }


def test_poll_recent_requests_50_and_upserts(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(api_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    spotify = _RecentSpotify([_recent_item("2026-09-14T12:30:45Z")])
    database = Database("sqlite:///:memory:")
    create_schema(database)

    assert poll_recent(spotify, database) == 1
    assert spotify.calls == [50]
    assert sleeps == []  # no rate-limit backoff on the happy path
    rows = all_listens_ordered(database)
    assert [row["track_uri"] for row in rows] == ["spotify:track:1"]
    assert rows[0]["played_at"] == "2026-09-14T12:30:45.000Z"

    # A second poll of the same play is idempotent.
    assert poll_recent(spotify, database) == 0
    assert len(all_listens_ordered(database)) == 1
