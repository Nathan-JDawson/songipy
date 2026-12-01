from app.library import _MAX_PAGES, get_album_tracks, iter_saved_tracks, resolve_track_to_album_map
from app.picker_logic import pick_dominant_album


class PartialSpotify:
    def tracks(self, batch: list[str]) -> dict:
        return {
            "tracks": [
                None,
                {"uri": None, "album": {"id": "a"}},
                {"uri": "u", "album": {}},
                {"uri": "v", "album": {"id": "album-v"}},
            ]
        }


# --- resolve_track_to_album_map ------------------------------------------


class MetadataSpotify:
    """Returns a full-ish album object so the trimmed map shape is exercised."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def tracks(self, batch: list[str]) -> dict:
        self.batches.append(list(batch))
        return {
            "tracks": [
                {
                    "uri": uri,
                    "album": {
                        "id": f"album-{uri}",
                        "name": f"Album {uri}",
                        "artists": [{"name": "Artist"}],
                        "images": [{"url": f"http://img/{uri}.png"}],
                        "total_tracks": 10,
                        "release_date": "2024-01-01",
                    },
                }
                for uri in batch
            ]
        }


def test_resolve_track_to_album_map_batches_over_50_distinct_uris() -> None:
    spotify = MetadataSpotify()
    uris = [f"spotify:track:{i}" for i in range(120)]

    result = resolve_track_to_album_map(spotify, uris)

    assert [len(batch) for batch in spotify.batches] == [50, 50, 20]
    assert len(result) == 120
    assert result["spotify:track:0"] == {
        "id": "album-spotify:track:0",
        "name": "Album spotify:track:0",
        "artists": [{"name": "Artist"}],
        "images": [{"url": "http://img/spotify:track:0.png"}],
        "total_tracks": 10,
    }


def test_resolve_track_to_album_map_dedupes_input_uris() -> None:
    spotify = MetadataSpotify()

    resolve_track_to_album_map(spotify, ["a", "a", "b"])

    assert spotify.batches == [["a", "b"]]


def test_resolve_track_to_album_map_skips_null_tracks_and_missing_album_ids() -> None:
    result = resolve_track_to_album_map(PartialSpotify(), ["x"])

    assert result == {
        "v": {
            "id": "album-v",
            "name": "",
            "artists": [],
            "images": [],
            "total_tracks": None,
        }
    }


def test_resolve_track_to_album_map_empty_input() -> None:
    spotify = MetadataSpotify()
    assert resolve_track_to_album_map(spotify, []) == {}
    assert spotify.batches == []


# --- pagination caps -----------------------------------------------------


class _AlwaysNextSavedTracks:
    """Ignores offset and always advertises a next page."""

    def __init__(self) -> None:
        self.calls = 0

    def current_user_saved_tracks(self, limit: int = 50, offset: int = 0) -> dict:
        self.calls += 1
        return {"items": [{"track": {"uri": "spotify:track:x"}}], "next": "next"}


class _AlwaysNextAlbumTracks:
    """Ignores offset and always advertises a next page."""

    def __init__(self) -> None:
        self.calls = 0

    def album_tracks(self, album_id: str, limit: int = 50, offset: int = 0) -> dict:
        self.calls += 1
        return {"items": [{"uri": "spotify:track:x"}], "next": "next"}


def test_iter_saved_tracks_stops_at_page_cap() -> None:
    spotify = _AlwaysNextSavedTracks()

    tracks = list(iter_saved_tracks(spotify))

    assert spotify.calls == _MAX_PAGES
    assert len(tracks) == _MAX_PAGES


def test_get_album_tracks_stops_at_page_cap() -> None:
    spotify = _AlwaysNextAlbumTracks()

    tracks = get_album_tracks(spotify, "album-A")

    assert spotify.calls == _MAX_PAGES
    assert len(tracks) == _MAX_PAGES


# --- pagination behavior -------------------------------------------------


class _SavedTrackPages:
    def __init__(self, pages: list[dict]) -> None:
        self._pages = pages
        self.calls: list[tuple[int, int]] = []

    def current_user_saved_tracks(self, limit: int = 50, offset: int = 0) -> dict:
        self.calls.append((limit, offset))
        return self._pages.pop(0)


def test_iter_saved_tracks_limit_stops_early() -> None:
    spotify = _SavedTrackPages(
        [{"items": [{"track": {"uri": "t1"}}, {"track": {"uri": "t2"}}], "next": "next"}]
    )

    tracks = list(iter_saved_tracks(spotify, limit=1))

    assert [track["uri"] for track in tracks] == ["t1"]
    assert spotify.calls == [(50, 0)]  # never asked for page two


def test_iter_saved_tracks_skips_null_tracks_and_terminates_on_next_null() -> None:
    spotify = _SavedTrackPages(
        [
            {"items": [{"track": None}, {"track": {"uri": "t1"}}], "next": "next"},
            {"items": [{"track": {"uri": "t2"}}], "next": None},
        ]
    )

    tracks = list(iter_saved_tracks(spotify))

    assert [track["uri"] for track in tracks] == ["t1", "t2"]
    assert spotify.calls == [(50, 0), (50, 2)]


class _AlbumTrackPages:
    def __init__(self, pages: list[dict]) -> None:
        self._pages = pages
        self.calls: list[tuple[int, int]] = []

    def album_tracks(self, album_id: str, limit: int = 50, offset: int = 0) -> dict:
        self.calls.append((limit, offset))
        return self._pages.pop(0)


def test_get_album_tracks_follows_pages_until_next_null() -> None:
    spotify = _AlbumTrackPages(
        [
            {"items": [{"uri": "u1"}], "next": "next"},
            {"items": [{"uri": "u2"}, {"uri": "u3"}], "next": None},
        ]
    )

    assert get_album_tracks(spotify, "album-A") == ["u1", "u2", "u3"]
    assert spotify.calls == [(50, 0), (50, 1)]


# --- pick_dominant_album (shared with sync-albums) -----------------------


def _album(album_id: str, *, total_tracks: int = 10, name: str = "Same Name") -> dict:
    return {
        "id": album_id,
        "name": name,
        "artists": [{"name": "Artist"}],
        "images": [],
        "total_tracks": total_tracks,
    }


def test_pick_dominant_album_majority_of_distinct_uris_wins() -> None:
    # 10 played tracks belong to the album, 1 to a same-named single.
    album = _album("album-10", total_tracks=10)
    single = _album("single-1", total_tracks=1)
    uris = [f"spotify:track:album{i}" for i in range(10)] + ["spotify:track:single0"]
    track_to_album = {uri: album for uri in uris[:-1]}
    track_to_album["spotify:track:single0"] = single

    assert pick_dominant_album(uris, track_to_album) == album


def test_pick_dominant_album_counts_distinct_uris_only() -> None:
    # Repeated plays of one URI must not inflate its album's count.
    album = _album("album-10", total_tracks=10)
    single = _album("single-1", total_tracks=1)
    track_to_album = {
        "a1": album,
        "a2": album,
        "s1": single,
    }

    # Three plays of the single vs two distinct album tracks: the album wins.
    assert pick_dominant_album(["s1", "s1", "s1", "a1", "a2"], track_to_album) == album


def test_pick_dominant_album_tiebreaks_by_total_tracks() -> None:
    short = _album("a-short", total_tracks=5)
    long = _album("z-long", total_tracks=12)
    track_to_album = {"x": short, "y": long}

    assert pick_dominant_album(["x", "y"], track_to_album) == long


def test_pick_dominant_album_tiebreaks_by_album_id() -> None:
    first = _album("a-first", total_tracks=10)
    second = _album("z-second", total_tracks=10)
    track_to_album = {"x": first, "y": second}

    assert pick_dominant_album(["y", "x"], track_to_album) == first


def test_pick_dominant_album_returns_none_when_nothing_resolves() -> None:
    assert pick_dominant_album([], {}) is None
    assert pick_dominant_album(["x"], {}) is None
    assert pick_dominant_album(["x"], {"y": _album("album")}) is None
    assert pick_dominant_album(["x"], {"x": {"name": "no id"}}) is None
