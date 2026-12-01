from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import spotipy
from fastapi.testclient import TestClient

from app import db as db_module
from app import picker, picker_logic


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _listen(album_name: str, track_uri: str, played_at: str) -> dict:
    return {"album_name": album_name, "track_uri": track_uri, "played_at": played_at}


# --- group_recent_albums -------------------------------------------------


def test_group_recent_albums_window_filtering() -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("Old", "o1", _iso(now - timedelta(days=40))),
        _listen("Old", "o2", _iso(now - timedelta(days=40))),
        _listen("Old", "o3", _iso(now - timedelta(days=40))),
        _listen("New", "n1", _iso(now - timedelta(days=2))),
        _listen("New", "n2", _iso(now - timedelta(days=2))),
        _listen("New", "n3", _iso(now - timedelta(days=2))),
    ]
    entries = picker_logic.group_recent_albums(
        listens, window_days=30, min_distinct_tracks=3, now=now
    )
    assert [e.key for e in entries] == ["New"]


def test_group_recent_albums_min_distinct_tracks_rule() -> None:
    now = datetime.now(UTC)
    # Album A only 2 distinct tracks -> excluded; B has 3 -> included.
    listens = [
        _listen("A", "a1", _iso(now - timedelta(days=1))),
        _listen("A", "a2", _iso(now - timedelta(days=1))),
        _listen("B", "b1", _iso(now - timedelta(days=1))),
        _listen("B", "b2", _iso(now - timedelta(days=1))),
        _listen("B", "b3", _iso(now - timedelta(days=1))),
    ]
    entries = picker_logic.group_recent_albums(
        listens, window_days=7, min_distinct_tracks=3, now=now
    )
    assert [e.key for e in entries] == ["B"]


def test_group_recent_albums_repeated_same_track_does_not_count() -> None:
    now = datetime.now(UTC)
    # 3 plays but only 1 distinct track -> excluded.
    listens = [
        _listen("A", "a1", _iso(now - timedelta(days=1))),
        _listen("A", "a1", _iso(now - timedelta(days=1, hours=2))),
        _listen("A", "a1", _iso(now - timedelta(days=1, hours=4))),
    ]
    entries = picker_logic.group_recent_albums(
        listens, window_days=7, min_distinct_tracks=3, now=now
    )
    assert entries == []


def test_group_recent_albums_sorts_by_last_played_desc() -> None:
    now = datetime.now(UTC)
    # B played most recently -> first.
    listens = [
        _listen("A", "a1", _iso(now - timedelta(days=3))),
        _listen("A", "a2", _iso(now - timedelta(days=3))),
        _listen("A", "a3", _iso(now - timedelta(days=3))),
        _listen("B", "b1", _iso(now - timedelta(days=1))),
        _listen("B", "b2", _iso(now - timedelta(days=1))),
        _listen("B", "b3", _iso(now - timedelta(days=1))),
    ]
    entries = picker_logic.group_recent_albums(
        listens, window_days=7, min_distinct_tracks=3, now=now
    )
    assert [e.key for e in entries] == ["B", "A"]


def test_group_recent_albums_caps_at_50() -> None:
    now = datetime.now(UTC)
    listens: list[dict] = []
    for i in range(60):
        for j in range(3):
            listens.append(
                _listen(
                    f"Album {i:02d}",
                    f"track-{i}-{j}",
                    _iso(now - timedelta(days=1, hours=i)),
                )
            )
    entries = picker_logic.group_recent_albums(
        listens, window_days=7, min_distinct_tracks=3, now=now
    )
    assert len(entries) == 50


def test_group_recent_albums_track_count_is_distinct() -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("A", "a1", _iso(now - timedelta(days=1))),
        _listen("A", "a1", _iso(now - timedelta(days=1, hours=2))),
        _listen("A", "a2", _iso(now - timedelta(days=1, hours=3))),
        _listen("A", "a3", _iso(now - timedelta(days=1, hours=4))),
    ]
    entries = picker_logic.group_recent_albums(
        listens, window_days=7, min_distinct_tracks=3, now=now
    )
    assert len(entries) == 1
    assert entries[0].track_count == 3


# --- flatten_album_tracks -------------------------------------------------


def _track(uri: str, disc: int, number: int) -> dict:
    return {"uri": uri, "disc_number": disc, "track_number": number}


def test_flatten_album_tracks_preserves_album_order() -> None:
    albums = [
        [{"uri": "a1"}, {"uri": "a2"}],
        [{"uri": "b1"}, {"uri": "b2"}],
    ]
    assert picker_logic.flatten_album_tracks(albums) == ["a1", "a2", "b1", "b2"]


def test_flatten_album_tracks_disc_aware() -> None:
    albums = [[_track("c2", 2, 1), _track("c1", 1, 1), _track("c3", 1, 2), _track("c4", 2, 2)]]
    assert picker_logic.flatten_album_tracks(albums) == ["c1", "c3", "c2", "c4"]


def test_flatten_album_tracks_keeps_uri_strings_in_order() -> None:
    albums = [["u3", "u1", "u2"]]
    assert picker_logic.flatten_album_tracks(albums) == ["u3", "u1", "u2"]


def test_flatten_album_tracks_preserves_cross_album_duplicates() -> None:
    # Same track on two albums appears twice (deluxe vs standard).
    albums = [[{"uri": "shared"}], [{"uri": "shared"}]]
    assert picker_logic.flatten_album_tracks(albums) == ["shared", "shared"]


def test_flatten_album_tracks_missing_metadata_uses_index_order() -> None:
    albums = [[{"uri": "x"}, {"uri": "y"}]]
    assert picker_logic.flatten_album_tracks(albums) == ["x", "y"]


# --- generate route + auth gate (FastAPI TestClient, fake Spotify) --------


class FakeSpotify:
    """Maps each track URI to an album id (``uri_to_album``), plus album tracklists.

    The album metadata returned by ``tracks()`` derives the album id from the
    track URI, so the picker's dedupe-by-album-id and id resolution are exercised
    with realistic ids.
    """

    def __init__(
        self,
        album_tracks: dict[str, list[dict]],
        uri_to_album: dict[str, str],
        saved_albums: list[dict] | tuple[dict, ...] = (),
        album_meta: dict[str, dict] | None = None,
    ) -> None:
        self._album_tracks = album_tracks
        self.uri_to_album = uri_to_album
        self._saved_albums = list(saved_albums)
        self._album_meta = dict(album_meta or {})
        self.calls = {
            "tracks": [],
            "album_tracks": [],
            "created": [],
            "added": [],
            "saved_albums": [],
        }

    def me(self) -> dict:
        return {"id": "user-1"}

    def tracks(self, uris: list[str]) -> dict:
        self.calls["tracks"].append(list(uris))
        items = []
        for uri in uris:
            album_id = self.uri_to_album.get(uri, f"album-{uri}")
            meta = self._album_meta.get(album_id, {})
            # Derive the album name from the id ("album-A" -> "Album A") so it
            # matches the DB's cached album_name in the fixtures, unless the
            # test supplies explicit metadata (e.g. several releases sharing a
            # name but differing in track count).
            name = meta.get("name") or " ".join(part.title() for part in album_id.split("-"))
            items.append(
                {
                    "uri": uri,
                    "album": {
                        "id": album_id,
                        "name": name,
                        "artists": meta.get("artists") or [{"name": "Artist"}],
                        "images": meta.get("images") or [{"url": f"http://img/{uri}.png"}],
                        "total_tracks": meta.get("total_tracks", 3),
                    },
                }
            )
        return {"tracks": items}

    def album_tracks(self, album_id: str, limit: int = 50, offset: int = 0) -> dict:
        self.calls["album_tracks"].append((album_id, limit, offset))
        items = self._album_tracks.get(album_id, [])
        page = items[offset : offset + limit]
        next_url = None
        if offset + len(page) < len(items):
            next_url = "https://api.spotify.com/v1/albums/x/tracks?next"
        return {"items": page, "next": next_url}

    def current_user_saved_albums(self, limit: int = 50, offset: int = 0) -> dict:
        self.calls["saved_albums"].append((limit, offset))
        page = self._saved_albums[offset : offset + limit]
        next_url = None
        if offset + len(page) < len(self._saved_albums):
            next_url = "https://api.spotify.com/v1/me/albums?next"
        return {"items": page, "next": next_url}

    def user_playlist_create(self, user_id: str, name: str, public: bool) -> dict:
        self.calls["created"].append((user_id, name, public))
        return {"id": "pl-1"}

    def playlist_add_items(self, playlist_id: str, uris: list[str]) -> dict:
        self.calls["added"].append((playlist_id, list(uris)))
        return {}


def _seed_db(listens: list[dict]) -> db_module.Database:
    db = db_module.Database("sqlite:///:memory:")
    db_module.create_schema(db)
    db_module.upsert_listens(db, listens)
    return db


def _make_client(
    db: db_module.Database,
    spotify: FakeSpotify,
    *,
    password: str | None = "",
    prefix: str | None = "",
    saved_albums_cache_ttl: float = 120.0,
    album_metadata_cache_ttl: float = 120.0,
    track_cache_ttl: float = 120.0,
) -> TestClient:
    # An explicit `password=""` disables the picker gate for this app instance
    # regardless of the ambient environment, so API tests are hermetic even when
    # the real `.env` sets PICKER_PASSWORD. An explicit `prefix=""` does the same
    # for PICKER_URL_PREFIX.
    app = picker.create_app(
        db=db,
        spotify_factory=lambda: spotify,
        password=password,
        prefix=prefix,
        saved_albums_cache_ttl=saved_albums_cache_ttl,
        album_metadata_cache_ttl=album_metadata_cache_ttl,
        track_cache_ttl=track_cache_ttl,
    )
    return TestClient(app)


def _recent_listens(n: int = 3) -> list[dict]:
    now = datetime.now(UTC)
    return [
        _listen("Album", f"spotify:track:r{i}", _iso(now - timedelta(days=1))) for i in range(n)
    ]


def _two_album_listens() -> list[dict]:
    """Two albums, each with 3 distinct tracks, A played more recently than B."""
    now = datetime.now(UTC)
    listens = [
        _listen("Album A", f"spotify:track:a{i}", _iso(now - timedelta(days=1))) for i in range(3)
    ]
    listens += [
        _listen("Album B", f"spotify:track:b{i}", _iso(now - timedelta(days=2))) for i in range(3)
    ]
    return listens


def _saved_item(
    album_id: str,
    added_at: str,
    *,
    name: str | None = None,
    artists: tuple[str, ...] = ("Artist",),
    tracks: int = 12,
    cover: str | None = None,
) -> dict:
    """Build one ``current_user_saved_albums`` wrapper item."""
    return {
        "added_at": added_at,
        "album": {
            "id": album_id,
            "name": name or album_id,
            "artists": [{"name": artist} for artist in artists],
            "images": [{"url": cover}] if cover else [],
            "total_tracks": tracks,
        },
    }


def test_generate_creates_public_playlist_no_songipy_prefix_exact_order() -> None:
    db = _seed_db(_two_album_listens())
    # A's tracklist is out of album order on disc 2 vs disc 1; B is in order.
    spotify = FakeSpotify(
        {
            "album-A": [
                _track("spotify:track:a1", 2, 1),
                _track("spotify:track:a0", 1, 1),
                _track("spotify:track:a2", 1, 2),
            ],
            "album-B": [
                _track("spotify:track:b0", 1, 1),
                _track("spotify:track:b1", 1, 2),
                _track("spotify:track:b2", 1, 3),
            ],
        },
        uri_to_album={
            "spotify:track:a0": "album-A",
            "spotify:track:a1": "album-A",
            "spotify:track:a2": "album-A",
            "spotify:track:b0": "album-B",
            "spotify:track:b1": "album-B",
            "spotify:track:b2": "album-B",
        },
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=7").json()["albums"]
    by_name = {r["name"]: r["album_id"] for r in rows}
    assert by_name["Album A"] == "album-A"
    assert by_name["Album B"] == "album-B"

    # Request B then A -> exact flattened order follows the requested album order.
    resp = client.post(
        "/api/generate",
        json={"title": "My Picks", "album_ids": [by_name["Album B"], by_name["Album A"]]},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["playlist_id"] == "pl-1"
    assert data["url"] == "https://open.spotify.com/playlist/pl-1"
    assert data["track_count"] == 6

    created = spotify.calls["created"]
    assert len(created) == 1
    user_id, name, public = created[0]
    assert user_id == "user-1"
    assert name == "My Picks"
    assert public is True
    assert not name.startswith("Songipy/")

    added = spotify.calls["added"]
    assert len(added) == 1
    _, uris = added[0]
    # B first, then A's disc-aware order: disc1 tracks (a0, a2) before disc2 (a1).
    assert uris == [
        "spotify:track:b0",
        "spotify:track:b1",
        "spotify:track:b2",
        "spotify:track:a0",
        "spotify:track:a2",
        "spotify:track:a1",
    ]


def test_generate_batches_tracks_over_100() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {"album-A": [_track(f"spotify:track:x{i}", 1, i + 1) for i in range(150)]},
        uri_to_album={"spotify:track:r0": "album-A"},
    )
    client = _make_client(db, spotify)

    resp = client.post("/api/generate", json={"title": "Big", "album_ids": ["album-A"]})
    assert resp.status_code == 200
    assert resp.json()["track_count"] == 150
    assert len(spotify.calls["added"]) == 2


# --- multi-release disambiguation ----------------------------------------


def test_api_albums_picks_dominant_release_over_representative_track() -> None:
    # A 1-track single and a 10-track album share the name "Dead Company".
    # The single was played first, so it is the representative URI; the album
    # owns 10 of the entry's 11 distinct played tracks and must win.
    now = datetime.now(UTC)
    listens = [_listen("Dead Company", "spotify:track:single0", _iso(now - timedelta(days=2)))]
    listens += [
        _listen("Dead Company", f"spotify:track:album{i}", _iso(now - timedelta(days=1)))
        for i in range(10)
    ]
    db = _seed_db(listens)
    album_tracks = [_track(f"spotify:track:album{i}", 1, i + 1) for i in range(10)]
    spotify = FakeSpotify(
        {
            "dead-album": album_tracks,
            "dead-single": [_track("spotify:track:single0", 1, 1)],
        },
        uri_to_album={
            "spotify:track:single0": "dead-single",
            **{f"spotify:track:album{i}": "dead-album" for i in range(10)},
        },
        album_meta={
            "dead-album": {"name": "Dead Company", "total_tracks": 10},
            "dead-single": {"name": "Dead Company", "total_tracks": 1},
        },
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=7").json()["albums"]
    assert len(rows) == 1
    assert rows[0]["album_id"] == "dead-album"
    assert rows[0]["name"] == "Dead Company"
    assert rows[0]["track_count"] == 10
    assert rows[0]["resolvable"] is True

    tracks = client.get("/api/albums/dead-album/tracks").json()["tracks"]
    assert [track["uri"] for track in tracks] == [track["uri"] for track in album_tracks]


class _UnresolvableAlbumSpotify(FakeSpotify):
    """A client whose track objects never carry a usable album."""

    def tracks(self, uris: list[str]) -> dict:
        self.calls["tracks"].append(list(uris))
        return {"tracks": [{"uri": uri, "album": {}} for uri in uris]}


def test_api_albums_unresolvable_entry_keeps_name_key_fallback() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, _UnresolvableAlbumSpotify({}, uri_to_album={}))

    rows = client.get("/api/albums?window=7").json()["albums"]
    assert len(rows) == 1
    row = rows[0]
    assert row["album_id"] == "Album"  # falls back to the grouping key
    assert row["name"] == "Album"
    assert row["artist"] == ""
    assert row["cover_url"] is None
    assert row["track_count"] == 3  # distinct DB tracks in the window
    assert row["source"] == "listened"
    assert row["resolvable"] is False  # name-key fallback -> unusable as a Spotify id


class _FailingAlbumTracksSpotify(FakeSpotify):
    """A client whose album lookup fails with a Spotify 404."""

    def album_tracks(self, album_id: str, limit: int = 50, offset: int = 0) -> dict:
        self.calls["album_tracks"].append((album_id, limit, offset))
        raise spotipy.SpotifyException(404, -1, "album not found")


def test_album_tracks_unusable_id_returns_404_not_500() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, _FailingAlbumTracksSpotify({}, uri_to_album={}))

    resp = client.get("/api/albums/name-key-album/tracks")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "album tracks unavailable"


def test_generate_with_only_unresolvable_row_creates_nothing() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = _UnresolvableAlbumSpotify({}, uri_to_album={})
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=7").json()["albums"]
    assert rows[0]["resolvable"] is False

    resp = client.post("/api/generate", json={"title": "Nope", "album_ids": [rows[0]["album_id"]]})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "no tracks resolved"
    # No stranded empty playlist: nothing was created or populated.
    assert spotify.calls["created"] == []
    assert spotify.calls["added"] == []


def test_spotify_client_created_once_across_requests() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:r{i}": "album-A" for i in range(3)},
    )
    built: list[FakeSpotify] = []

    def factory() -> FakeSpotify:
        built.append(spotify)
        return spotify

    app = picker.create_app(db=db, spotify_factory=factory, password="", prefix="")
    client = TestClient(app)

    assert client.get("/api/albums?window=7").status_code == 200
    assert client.get("/api/albums?window=30").status_code == 200
    assert len(built) == 1


def test_api_albums_reads_only_within_max_window(monkeypatch) -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("Ancient", f"spotify:track:old{i}", _iso(now - timedelta(days=100)))
        for i in range(3)
    ]
    listens += [
        _listen("Borderline", f"spotify:track:edge{i}", _iso(now - timedelta(days=92)))
        for i in range(3)
    ]
    listens += [
        _listen("Recent", f"spotify:track:new{i}", _iso(now - timedelta(days=1))) for i in range(3)
    ]
    db = _seed_db(listens)
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:new{i}": "album-new" for i in range(3)},
    )

    captured: dict[str, str] = {}
    real_listens_since = db_module.listens_since

    def spy(database, iso_ts):
        captured["cutoff"] = iso_ts
        return real_listens_since(database, iso_ts)

    monkeypatch.setattr(picker.db_module, "listens_since", spy)

    def fail_full_scan(database):
        raise AssertionError("api_albums must not load every listen")

    monkeypatch.setattr(picker.db_module, "all_listens_ordered", fail_full_scan)

    client = _make_client(db, spotify)
    rows = client.get("/api/albums?window=90").json()["albums"]

    # Only the in-window album survives; older listens were never fetched.
    assert [row["album_id"] for row in rows] == ["album-new"]
    assert set(spotify.calls["tracks"][0]) == {f"spotify:track:new{i}" for i in range(3)}

    # The read cutoff is 91 days back, formatted like the stored rows.
    cutoff = picker_logic.parse_iso_timestamp(captured["cutoff"])
    assert cutoff is not None
    assert timedelta(days=91) - timedelta(seconds=5) <= now - cutoff < timedelta(days=92)
    assert captured["cutoff"].endswith("Z")
    assert captured["cutoff"][-4:-1].isdigit()  # millisecond precision


def test_album_metadata_cache_within_ttl() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:r{i}": "album-A" for i in range(3)},
    )
    client = _make_client(db, spotify, album_metadata_cache_ttl=120.0)

    client.get("/api/albums?window=7")
    client.get("/api/albums?window=30")
    assert len(spotify.calls["tracks"]) == 1


def test_album_metadata_cache_disabled_with_zero_ttl() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:r{i}": "album-A" for i in range(3)},
    )
    client = _make_client(db, spotify, album_metadata_cache_ttl=0)

    client.get("/api/albums?window=7")
    client.get("/api/albums?window=7")
    assert len(spotify.calls["tracks"]) == 2


def test_album_metadata_cache_remembers_unresolvable_tracks() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = _UnresolvableAlbumSpotify({}, uri_to_album={})
    client = _make_client(db, spotify, album_metadata_cache_ttl=120.0)

    client.get("/api/albums?window=7")
    client.get("/api/albums?window=7")
    assert len(spotify.calls["tracks"]) == 1


def test_album_metadata_cache_ttl_expiry(monkeypatch) -> None:
    class Clock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(picker, "time", clock)

    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:r{i}": "album-A" for i in range(3)},
    )
    client = _make_client(db, spotify, album_metadata_cache_ttl=10.0)

    client.get("/api/albums?window=7")
    client.get("/api/albums?window=7")  # within TTL -> cached
    assert len(spotify.calls["tracks"]) == 1

    clock.now += 11.0
    client.get("/api/albums?window=7")  # expired -> refetch
    assert len(spotify.calls["tracks"]) == 2


def test_album_metadata_cache_partial_hit_refetches_only_new_uris() -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("Album A", f"spotify:track:a{i}", _iso(now - timedelta(days=1))) for i in range(3)
    ]
    listens += [
        _listen("Album B", f"spotify:track:b{i}", _iso(now - timedelta(days=40))) for i in range(3)
    ]
    db = _seed_db(listens)
    spotify = FakeSpotify(
        {},
        uri_to_album={
            **{f"spotify:track:a{i}": "album-A" for i in range(3)},
            **{f"spotify:track:b{i}": "album-B" for i in range(3)},
        },
    )
    client = _make_client(db, spotify, album_metadata_cache_ttl=120.0)

    client.get("/api/albums?window=7")  # resolves album A only
    client.get("/api/albums?window=90")  # album A cached; only B is new
    assert len(spotify.calls["tracks"]) == 2
    assert set(spotify.calls["tracks"][0]) == {f"spotify:track:a{i}" for i in range(3)}
    assert set(spotify.calls["tracks"][1]) == {f"spotify:track:b{i}" for i in range(3)}


# --- album tracklist cache (preview + generate) --------------------------


def test_track_cache_two_expands_fetch_once() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify({"album-A": [_track("spotify:track:x0", 1, 1)]}, uri_to_album={})
    client = _make_client(db, spotify)

    client.get("/api/albums/album-A/tracks")
    client.get("/api/albums/album-A/tracks")

    assert len(spotify.calls["album_tracks"]) == 1


def test_generate_reuses_previewed_tracklist() -> None:
    db = _seed_db(_recent_listens(3))
    tracks = [_track(f"spotify:track:x{i}", 1, i + 1) for i in range(3)]
    spotify = FakeSpotify({"album-A": tracks}, uri_to_album={})
    client = _make_client(db, spotify)

    preview = client.get("/api/albums/album-A/tracks")
    assert preview.status_code == 200
    resp = client.post("/api/generate", json={"title": "Picks", "album_ids": ["album-A"]})

    assert resp.status_code == 200
    assert resp.json()["track_count"] == 3
    assert len(spotify.calls["album_tracks"]) == 1  # Generate reused the preview


def test_track_cache_ttl_expiry(monkeypatch) -> None:
    class Clock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(picker, "time", clock)

    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify({"album-A": [_track("spotify:track:x0", 1, 1)]}, uri_to_album={})
    client = _make_client(db, spotify, track_cache_ttl=10.0)

    client.get("/api/albums/album-A/tracks")
    client.get("/api/albums/album-A/tracks")  # within TTL -> cached
    assert len(spotify.calls["album_tracks"]) == 1

    clock.now += 11.0
    client.get("/api/albums/album-A/tracks")  # expired -> refetch
    assert len(spotify.calls["album_tracks"]) == 2


def test_track_cache_disabled_with_zero_ttl() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify({"album-A": [_track("spotify:track:x0", 1, 1)]}, uri_to_album={})
    client = _make_client(db, spotify, track_cache_ttl=0)

    client.get("/api/albums/album-A/tracks")
    client.get("/api/albums/album-A/tracks")

    assert len(spotify.calls["album_tracks"]) == 2


def test_api_albums_resolves_union_in_one_batched_call() -> None:
    db = _seed_db(_two_album_listens())
    spotify = FakeSpotify(
        {},
        uri_to_album={
            **{f"spotify:track:a{i}": "album-A" for i in range(3)},
            **{f"spotify:track:b{i}": "album-B" for i in range(3)},
        },
    )
    client = _make_client(db, spotify)

    client.get("/api/albums?window=7")
    assert len(spotify.calls["tracks"]) == 1
    assert set(spotify.calls["tracks"][0]) == {
        f"spotify:track:{letter}{i}" for letter in "ab" for i in range(3)
    }


def test_generate_requires_title() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}))
    resp = client.post("/api/generate", json={"title": "   ", "album_ids": ["a"]})
    assert resp.status_code == 400


def test_generate_requires_albums() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}))
    resp = client.post("/api/generate", json={"title": "Picks", "album_ids": []})
    assert resp.status_code == 400


# --- saved-album (library) source ----------------------------------------


def test_added_at_in_window_accepts_iso_variants() -> None:
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    for added_at in (
        "2026-11-20T00:00:00Z",
        "2026-11-20T00:00:00+00:00",
        "2026-11-20T00:00:00.123456Z",
    ):
        assert picker_logic.added_at_in_window(added_at, window_days=30, now=now) is True


def test_added_at_in_window_rejects_bad_or_outside() -> None:
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    for added_at in (None, "", "not-a-date", "2026-01-01T00:00:00Z"):
        assert picker_logic.added_at_in_window(added_at, window_days=30, now=now) is False


def test_added_at_in_window_includes_exact_cutoff() -> None:
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    cutoff = now - timedelta(days=30)
    assert picker_logic.added_at_in_window(_iso(cutoff), window_days=30, now=now) is True
    assert (
        picker_logic.added_at_in_window(
            _iso(cutoff - timedelta(microseconds=1)), window_days=30, now=now
        )
        is False
    )


def test_group_saved_albums_filters_sorts_and_extracts_fields() -> None:
    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    items = [
        _saved_item("old", "2026-10-01T00:00:00Z"),
        _saved_item(
            "new",
            "2026-11-24T00:00:00Z",
            name="New Album",
            artists=("A", "B"),
            tracks=9,
            cover="http://c/new.png",
        ),
        _saved_item("mid", "2026-11-20T00:00:00Z"),
        {"added_at": "2026-11-24T00:00:00Z", "album": {"name": "No Id"}},
        {"added_at": "2026-11-24T00:00:00Z"},
    ]

    entries = picker_logic.group_saved_albums(items, window_days=30, now=now)
    assert [entry.album_id for entry in entries] == ["new", "mid"]
    first = entries[0]
    assert first.name == "New Album"
    assert first.artist == "A, B"
    assert first.cover_url == "http://c/new.png"
    assert first.total_tracks == 9
    assert first.added_at == "2026-11-24T00:00:00Z"

    wider = picker_logic.group_saved_albums(items, window_days=90, now=now)
    assert [entry.album_id for entry in wider] == ["new", "mid", "old"]


def test_merge_rows_prefers_listened_dedupes_and_sorts() -> None:
    listened = [
        {
            "album_id": "dup",
            "name": "Dup listened",
            "last_played_at": "2026-11-20T00:00:00Z",
            "added_at": None,
            "source": "listened",
            "recency_at": "2026-11-20T00:00:00Z",
        },
        {
            "album_id": "played",
            "name": "Played",
            "last_played_at": "2026-11-10T00:00:00Z",
            "added_at": None,
            "source": "listened",
            "recency_at": "2026-11-10T00:00:00Z",
        },
    ]
    library = [
        {
            "album_id": "dup",
            "name": "Dup saved",
            "last_played_at": None,
            "added_at": "2026-11-24T00:00:00Z",
            "source": "library",
            "recency_at": "2026-11-24T00:00:00Z",
        },
        {
            "album_id": "saved",
            "name": "Saved",
            "last_played_at": None,
            "added_at": "2026-11-23T00:00:00Z",
            "source": "library",
            "recency_at": "2026-11-23T00:00:00Z",
        },
    ]

    merged = picker_logic.merge_rows_by_recency(listened, library)
    assert [row["album_id"] for row in merged] == ["saved", "dup", "played"]
    assert merged[1]["source"] == "listened"
    assert merged[1]["name"] == "Dup listened"
    assert all("recency_at" not in row for row in merged)


def test_merge_rows_caps_at_limit_keeping_newest() -> None:
    base = datetime(2026, 11, 1, tzinfo=UTC)
    rows = [{"album_id": f"a{i}", "recency_at": _iso(base + timedelta(hours=i))} for i in range(60)]
    merged = picker_logic.merge_rows_by_recency([], rows, limit=5)
    assert [row["album_id"] for row in merged] == ["a59", "a58", "a57", "a56", "a55"]


def test_merge_rows_unparseable_recency_sorts_last() -> None:
    rows = [
        {"album_id": "bad", "recency_at": "not-a-date"},
        {"album_id": "good", "recency_at": "2026-11-20T00:00:00Z"},
    ]
    merged = picker_logic.merge_rows_by_recency([], rows)
    assert [row["album_id"] for row in merged] == ["good", "bad"]


def test_api_albums_includes_zero_listen_library_album() -> None:
    added_at = _iso(datetime.now(UTC) - timedelta(days=2))
    db = _seed_db([])
    spotify = FakeSpotify(
        {},
        uri_to_album={},
        saved_albums=[
            _saved_item(
                "saved-1",
                added_at,
                name="Saved One",
                artists=("A", "B"),
                tracks=10,
                cover="http://c/1.png",
            )
        ],
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=30").json()["albums"]
    assert rows == [
        {
            "album_id": "saved-1",
            "name": "Saved One",
            "artist": "A, B",
            "cover_url": "http://c/1.png",
            "track_count": 10,
            "last_played_at": None,
            "added_at": added_at,
            "source": "library",
            "resolvable": True,
        }
    ]
    # Library metadata comes from the saved-album object, not the tracks API.
    assert spotify.calls["tracks"] == []


def test_api_albums_library_respects_window() -> None:
    added_at = _iso(datetime.now(UTC) - timedelta(days=40))
    db = _seed_db([])
    spotify = FakeSpotify({}, uri_to_album={}, saved_albums=[_saved_item("old", added_at)])
    client = _make_client(db, spotify)

    assert client.get("/api/albums?window=30").json()["albums"] == []
    rows = client.get("/api/albums?window=90").json()["albums"]
    assert [row["album_id"] for row in rows] == ["old"]
    assert rows[0]["source"] == "library"


def test_album_played_40d_ago_but_saved_2d_ago_is_library_in_30d_window() -> None:
    now = datetime.now(UTC)
    added_at = _iso(now - timedelta(days=2))
    listens = [
        _listen("Old Album", f"spotify:track:o{i}", _iso(now - timedelta(days=40)))
        for i in range(3)
    ]
    db = _seed_db(listens)
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:o{i}": "album-old" for i in range(3)},
        saved_albums=[_saved_item("album-old", added_at, name="Old Album")],
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=30").json()["albums"]
    assert len(rows) == 1
    assert rows[0]["album_id"] == "album-old"
    assert rows[0]["source"] == "library"
    assert rows[0]["last_played_at"] is None
    assert rows[0]["added_at"] == added_at


def test_api_albums_dedupes_listened_over_library() -> None:
    db = _seed_db(_two_album_listens())
    spotify = FakeSpotify(
        {},
        uri_to_album={
            f"spotify:track:{letter}{i}": f"album-{letter.upper()}"
            for letter in "ab"
            for i in range(3)
        },
        saved_albums=[_saved_item("album-A", _iso(datetime.now(UTC) - timedelta(days=1)))],
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=7").json()["albums"]
    album_a_rows = [row for row in rows if row["album_id"] == "album-A"]
    assert len(album_a_rows) == 1
    assert album_a_rows[0]["source"] == "listened"
    assert album_a_rows[0]["added_at"] is None
    assert album_a_rows[0]["last_played_at"] is not None


def test_api_albums_merges_by_recency() -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("Album A", f"spotify:track:a{i}", _iso(now - timedelta(days=3))) for i in range(3)
    ]
    db = _seed_db(listens)
    spotify = FakeSpotify(
        {},
        uri_to_album={f"spotify:track:a{i}": "album-A" for i in range(3)},
        saved_albums=[_saved_item("saved-1", _iso(now - timedelta(days=1)))],
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=7").json()["albums"]
    assert [row["album_id"] for row in rows] == ["saved-1", "album-A"]


def test_saved_albums_paging_stops_at_first_out_of_window_item() -> None:
    now = datetime.now(UTC)
    recent = _iso(now - timedelta(days=1))
    old = _iso(now - timedelta(days=40))
    items = [_saved_item(f"new{i}", recent) for i in range(60)]
    items.append(_saved_item("old", old))
    items += [_saved_item(f"after{i}", recent) for i in range(60)]

    db = _seed_db([])
    spotify = FakeSpotify({}, uri_to_album={}, saved_albums=items)
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=30").json()["albums"]
    # Paging stops as soon as the out-of-window item is seen (page 3 never fetched).
    assert spotify.calls["saved_albums"] == [(50, 0), (50, 50)]
    assert len(rows) == 50  # MAX_ALBUMS cap
    assert all(row["source"] == "library" for row in rows)


def test_saved_albums_all_in_window_multipage_terminates() -> None:
    now = datetime.now(UTC)
    items = [_saved_item(f"a{i}", _iso(now - timedelta(days=1, seconds=i))) for i in range(60)]
    db = _seed_db([])
    spotify = FakeSpotify({}, uri_to_album={}, saved_albums=items)
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=30").json()["albums"]
    # No out-of-window item, so paging ends via next=null after two pages.
    assert spotify.calls["saved_albums"] == [(50, 0), (50, 50)]
    assert len(rows) == 50  # MAX_ALBUMS cap


class _AlwaysNextSpotify(FakeSpotify):
    """A misbehaving client that ignores offset and always advertises ``next``."""

    def __init__(self, saved_item: dict) -> None:
        super().__init__({}, {})
        self._item = saved_item

    def current_user_saved_albums(self, limit: int = 50, offset: int = 0) -> dict:
        self.calls["saved_albums"].append((limit, offset))
        return {"items": [self._item], "next": "https://api.spotify.com/v1/me/albums?next"}


def test_saved_albums_loop_guard_bounds_pages() -> None:
    recent = _iso(datetime.now(UTC) - timedelta(days=1))
    spotify = _AlwaysNextSpotify(_saved_item("loop", recent))
    db = _seed_db([])
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=30").json()["albums"]
    assert len(spotify.calls["saved_albums"]) == picker._MAX_SAVED_ALBUM_PAGES
    assert [row["album_id"] for row in rows] == ["loop"]


def test_generate_with_zero_listen_library_album() -> None:
    added_at = _iso(datetime.now(UTC) - timedelta(days=2))
    tracks = [_track(f"spotify:track:s{i}", 1, i + 1) for i in range(4)]
    db = _seed_db([])
    spotify = FakeSpotify(
        {"saved-1": tracks}, uri_to_album={}, saved_albums=[_saved_item("saved-1", added_at)]
    )
    client = _make_client(db, spotify)

    rows = client.get("/api/albums?window=30").json()["albums"]
    assert [row["album_id"] for row in rows] == ["saved-1"]

    resp = client.post("/api/generate", json={"title": "Library", "album_ids": ["saved-1"]})
    assert resp.status_code == 200
    assert resp.json()["track_count"] == 4
    assert spotify.calls["added"] == [("pl-1", [track["uri"] for track in tracks])]


def test_saved_albums_cache_within_ttl() -> None:
    db = _seed_db([])
    spotify = FakeSpotify(
        {},
        uri_to_album={},
        saved_albums=[_saved_item("saved-1", _iso(datetime.now(UTC) - timedelta(days=1)))],
    )
    client = _make_client(db, spotify, saved_albums_cache_ttl=120.0)

    client.get("/api/albums?window=30")
    client.get("/api/albums?window=30")
    assert len(spotify.calls["saved_albums"]) == 1


def test_saved_albums_cache_disabled_with_zero_ttl() -> None:
    db = _seed_db([])
    spotify = FakeSpotify(
        {},
        uri_to_album={},
        saved_albums=[_saved_item("saved-1", _iso(datetime.now(UTC) - timedelta(days=1)))],
    )
    client = _make_client(db, spotify, saved_albums_cache_ttl=0)

    client.get("/api/albums?window=30")
    client.get("/api/albums?window=30")
    assert len(spotify.calls["saved_albums"]) == 2


def test_saved_albums_cache_ttl_expiry_and_per_window(monkeypatch) -> None:
    class Clock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

    clock = Clock()
    # Patch only the picker module's `time` reference, not the global module.
    monkeypatch.setattr(picker, "time", clock)

    db = _seed_db([])
    spotify = FakeSpotify(
        {},
        uri_to_album={},
        saved_albums=[_saved_item("saved-1", _iso(datetime.now(UTC) - timedelta(days=1)))],
    )
    client = _make_client(db, spotify, saved_albums_cache_ttl=10.0)

    client.get("/api/albums?window=7")
    client.get("/api/albums?window=30")
    client.get("/api/albums?window=7")  # still within TTL -> cached
    assert spotify.calls["saved_albums"] == [(50, 0), (50, 0)]

    clock.now += 11.0
    client.get("/api/albums?window=7")  # expired -> refetch
    assert spotify.calls["saved_albums"] == [(50, 0), (50, 0), (50, 0)]


# --- auth gate -----------------------------------------------------------


def test_auth_gate_blocks_unauth_and_allows_login() -> None:
    # The password is passed explicitly to `create_app`, so this test never
    # depends on the ambient environment (no .env / env var needed or read).
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify({}, uri_to_album={})
    app = picker.create_app(db=db, spotify_factory=lambda: spotify, password="secret", prefix="")
    client = TestClient(app)

    # Unauthenticated API -> 401.
    assert client.get("/api/albums").status_code == 401
    assert client.get("/api/albums/x/tracks").status_code == 401
    assert client.post("/api/generate", json={"title": "x", "album_ids": []}).status_code == 401

    # Root shows the login form when not authed.
    root = client.get("/")
    assert root.status_code == 200
    assert "Password" in root.text

    # Wrong password -> 401.
    assert client.post("/login", data={"password": "wrong"}).status_code == 401

    # Correct password sets a cookie and redirects.
    resp = client.post("/login", data={"password": "secret"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "picker_session" in resp.headers.get("set-cookie", "")

    # With the cookie, API calls pass.
    authed = client.post("/login", data={"password": "secret"}, follow_redirects=False)
    client.cookies.set("picker_session", _cookie_value(authed))
    assert client.get("/api/albums").status_code == 200
    assert client.post("/api/generate", json={"title": "x", "album_ids": ["a"]}).status_code != 401


def test_no_password_gate_when_unset() -> None:
    # A gate-less app instance: explicit empty password, no ambient env needed.
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify({}, uri_to_album={})
    client = _make_client(db, spotify, password="")
    # Root serves the page (not the login form) and API is open.
    assert "Password" not in client.get("/").text
    assert client.get("/api/albums").status_code == 200


def test_login_rejected_when_gate_disabled() -> None:
    # With an empty gate password, /login has nothing to authenticate against.
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify({}, uri_to_album={})
    client = _make_client(db, spotify, password="")
    assert client.post("/login", data={"password": "anything"}).status_code == 401


def _cookie_value(resp) -> str:
    set_cookie = resp.headers["set-cookie"]
    for part in set_cookie.split(";"):
        if part.strip().startswith("picker_session="):
            return part.strip().split("=", 1)[1]
    raise AssertionError("no picker_session cookie in response")


# --- mount prefix (reverse proxy under /picker) --------------------------


def test_prefix_serves_page_and_api_as_root() -> None:
    db = _seed_db(_two_album_listens())
    spotify = FakeSpotify({}, uri_to_album={})
    client = _make_client(db, spotify, prefix="/picker")

    root = client.get("/")
    without_slash = client.get("/picker")
    with_slash = client.get("/picker/")
    assert root.status_code == 200
    assert without_slash.status_code == 200
    assert with_slash.status_code == 200
    assert "Songipy Picker" in root.text
    assert without_slash.text == root.text
    assert with_slash.text == root.text

    root_api = client.get("/api/albums?window=7")
    prefix_api = client.get("/picker/api/albums?window=7")
    assert root_api.status_code == 200
    assert prefix_api.status_code == 200
    assert prefix_api.json() == root_api.json()


def test_prefix_handles_tracks_route() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {"album-A": [_track("spotify:track:x0", 1, 1)]},
        uri_to_album={"spotify:track:r0": "album-A"},
    )
    client = _make_client(db, spotify, prefix="/picker")
    assert client.get("/picker/api/albums/album-A/tracks").json() == {
        "tracks": [
            {
                "uri": "spotify:track:x0",
                "name": "",
                "artist": "",
                "disc_number": 1,
                "track_number": 1,
            }
        ]
    }


def test_prefix_disabled_leaves_unprefixed_routes_only() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), prefix="")

    assert client.get("/").status_code == 200
    assert client.get("/api/albums").status_code == 200
    assert client.get("/picker").status_code == 404
    assert client.get("/picker/").status_code == 404
    assert client.get("/picker/api/albums").status_code == 404


def test_prefixed_login_and_logout_redirect_to_mount_point() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), password="secret", prefix="/picker")

    login = client.post("/picker/login", data={"password": "secret"}, follow_redirects=False)
    assert login.status_code == 303
    assert login.headers["location"] == "/picker/"

    logout = client.post("/picker/logout", follow_redirects=False)
    assert logout.status_code == 303
    assert logout.headers["location"] == "/picker/"


def test_unprefixed_login_and_logout_redirect_to_root() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), password="secret", prefix="/picker")

    login = client.post("/login", data={"password": "secret"}, follow_redirects=False)
    assert login.status_code == 303
    assert login.headers["location"] == "/"

    logout = client.post("/logout", follow_redirects=False)
    assert logout.status_code == 303
    assert logout.headers["location"] == "/"


def test_login_redirect_falls_back_to_same_origin_referer() -> None:
    # Case B: the proxy stripped /picker before forwarding, so the backend
    # cannot see the mount. The Referer (the page that submitted the form)
    # tells us where to land.
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), password="secret", prefix="/picker")

    resp = client.post(
        "/login",
        data={"password": "secret"},
        headers={"referer": "http://testserver/picker"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/picker"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("picker", "/picker"),
        ("/picker/", "/picker"),
        ("/", ""),
        ("", ""),
        (None, ""),
        ("  /picker/  ", "/picker"),
    ],
)
def test_normalize_prefix_variants(raw: str | None, expected: str) -> None:
    assert picker._normalize_prefix(raw) == expected


def test_prefix_does_not_match_partial_segment() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), prefix="/picker")
    assert client.get("/pickerx/api/albums").status_code == 404


def test_trailing_slash_requests_match_canonical_under_prefix() -> None:
    db = _seed_db(_two_album_listens())
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), prefix="/picker")

    canonical = client.get("/picker/api/albums?window=7", follow_redirects=False)
    slashed = client.get("/picker/api/albums/?window=7", follow_redirects=False)
    assert slashed.status_code == canonical.status_code == 200
    assert slashed.json() == canonical.json()

    root_canonical = client.get("/api/albums?window=7", follow_redirects=False)
    root_slashed = client.get("/api/albums/?window=7", follow_redirects=False)
    assert root_slashed.status_code == root_canonical.status_code == 200
    assert root_slashed.json() == root_canonical.json()

    # The mount root keeps its slash and still serves the page (never a 307).
    page = client.get("/picker/", follow_redirects=False)
    assert page.status_code == 200
    assert "Songipy Picker" in page.text
    assert page.text == client.get("/", follow_redirects=False).text


def test_trailing_slash_login_matches_canonical_under_prefix() -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), password="secret", prefix="/picker")

    canonical = client.post("/picker/login", data={"password": "secret"}, follow_redirects=False)
    slashed = client.post("/picker/login/", data={"password": "secret"}, follow_redirects=False)
    assert slashed.status_code == canonical.status_code == 303
    assert slashed.headers["location"] == canonical.headers["location"] == "/picker/"


def test_trailing_slash_requests_work_with_prefix_disabled() -> None:
    db = _seed_db(_two_album_listens())
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), prefix="")

    canonical = client.get("/api/albums?window=7", follow_redirects=False)
    slashed = client.get("/api/albums/?window=7", follow_redirects=False)
    assert slashed.status_code == canonical.status_code == 200
    assert slashed.json() == canonical.json()

    gated = _make_client(
        _seed_db(_two_album_listens()),
        FakeSpotify({}, uri_to_album={}),
        password="secret",
        prefix="",
    )
    canonical_login = gated.post("/login", data={"password": "secret"}, follow_redirects=False)
    slashed_login = gated.post("/login/", data={"password": "secret"}, follow_redirects=False)
    assert slashed_login.status_code == canonical_login.status_code == 303
    assert slashed_login.headers["location"] == canonical_login.headers["location"] == "/"


class _PinnedRootPathMiddleware:
    """Test ASGI middleware that presets ``root_path`` like an upstream proxy."""

    def __init__(self, app, root_path: str) -> None:
        self.app = app
        self.root_path = root_path

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket"):
            scope = dict(scope)
            scope["root_path"] = self.root_path
        await self.app(scope, receive, send)


def test_preset_root_path_is_not_double_appended() -> None:
    db = _seed_db(_recent_listens(3))
    app = picker.create_app(
        db=db,
        spotify_factory=lambda: FakeSpotify({}, uri_to_album={}),
        password="secret",
        prefix="/picker",
    )
    # Added after create_app's normalizer, so it runs first (outermost).
    app.add_middleware(_PinnedRootPathMiddleware, root_path="/picker")
    client = TestClient(app)

    resp = client.post("/picker/login", data={"password": "secret"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/picker/"


def test_prefixed_generate_matches_unprefixed() -> None:
    db = _seed_db(_recent_listens(3))
    spotify = FakeSpotify(
        {"album-A": [_track("spotify:track:x0", 1, 1)]},
        uri_to_album={"spotify:track:r0": "album-A"},
    )
    client = _make_client(db, spotify, prefix="/picker")
    body = {"title": "Picks", "album_ids": ["album-A"]}

    root = client.post("/api/generate", json=body)
    prefixed = client.post("/picker/api/generate", json=body)
    assert prefixed.status_code == root.status_code == 200
    assert prefixed.json() == root.json()


def test_env_prefix_is_honored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICKER_URL_PREFIX", "/envpicker")
    db = _seed_db(_recent_listens(3))
    app = picker.create_app(
        db=db,
        spotify_factory=lambda: FakeSpotify({}, uri_to_album={}),
        password="",
    )
    client = TestClient(app)

    assert client.get("/envpicker/", follow_redirects=False).status_code == 200
    assert client.get("/picker/").status_code == 404


def test_env_prefix_empty_disables_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICKER_URL_PREFIX", "")
    db = _seed_db(_recent_listens(3))
    app = picker.create_app(
        db=db,
        spotify_factory=lambda: FakeSpotify({}, uri_to_album={}),
        password="",
    )
    client = TestClient(app)

    assert client.get("/").status_code == 200
    assert client.get("/picker/").status_code == 404


def test_login_redirect_accepts_cross_host_referer_path() -> None:
    # Case B behind a proxy that rewrites Host: the path is still usable.
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), password="secret", prefix="/picker")

    resp = client.post(
        "/login",
        data={"password": "secret"},
        headers={"referer": "https://rewritten-host/picker/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/picker/"


@pytest.mark.parametrize(
    "referer",
    [
        "//evil.example/picker",
        "https://rewritten-host//evil",
        "/\\evil",
        "not-a-path",
        "",
    ],
)
def test_login_redirect_rejects_unsafe_referers(referer: str) -> None:
    db = _seed_db(_recent_listens(3))
    client = _make_client(db, FakeSpotify({}, uri_to_album={}), password="secret", prefix="/picker")

    resp = client.post(
        "/login",
        data={"password": "secret"},
        headers={"referer": referer},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


# --- static regression guard --------------------------------------------


def test_picker_pages_use_no_root_absolute_same_origin_urls() -> None:
    html_path = Path(__file__).resolve().parents[1] / "src" / "app" / "static" / "picker.html"
    html = html_path.read_text(encoding="utf-8")

    for pattern in (
        'action="/',
        "action='/",
        'fetch("/',
        "fetch(`/",
        'href="/',
        "href='/",
        'src="/',
        'new URL("/',
    ):
        assert pattern not in html, f"root-absolute same-origin reference: {pattern}"

    assert 'action="/login"' not in picker.LOGIN_FORM
    assert 'action="/logout"' not in html


def test_picker_html_escapes_remote_strings_before_inner_html() -> None:
    html_path = Path(__file__).resolve().parents[1] / "src" / "app" / "static" / "picker.html"
    html = html_path.read_text(encoding="utf-8")

    # Values that can carry remote/raw text are escaped at every innerHTML sink.
    for escaped in (
        "escapeHtml(detail)",
        "escapeHtml(data.url)",
        "escapeHtml(when)",
        "escapeHtml(title)",
    ):
        assert escaped in html, f"unescaped innerHTML interpolation: {escaped}"

    # Unresolvable rows are dimmed and never selectable.
    assert "album.resolvable === false" in html or "album.resolvable !== false" in html
    assert "unresolvable" in html
