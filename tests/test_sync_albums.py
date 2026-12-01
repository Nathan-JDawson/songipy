import re
from datetime import UTC, datetime, timedelta

import app.__main__ as main_module
from app import albums, config, picker_logic


def _no_spotify(*args, **kwargs):
    raise AssertionError("dry-run must not create a Spotify client")


def _inject(monkeypatch, listens: list[dict], cutoffs: list[str] | None = None) -> None:
    monkeypatch.setattr(main_module, "_open_db", lambda **kwargs: object())

    def listens_since(db, cutoff):
        if cutoffs is not None:
            cutoffs.append(cutoff)
        return listens

    monkeypatch.setattr(main_module.db_module, "listens_since", listens_since)
    monkeypatch.setattr(main_module, "_get_spotify", _no_spotify)


def _listen(album_name: str, track_uri: str, played_at: str) -> dict:
    return {"album_name": album_name, "track_uri": track_uri, "played_at": played_at}


def _line(label: str, n_albums: int, names: str) -> str:
    plural = "" if n_albums == 1 else "s"
    head = rf"\[dry-run\] Songipy/Albums/{re.escape(label)} .* \({n_albums} album{plural}\)"
    return rf"{head}: {re.escape(names)}"


def test_sync_albums_dry_run_makes_no_spotify_calls(monkeypatch, capsys) -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("A", "a1", (now - timedelta(days=1)).isoformat()),
        _listen("A", "a2", (now - timedelta(days=1)).isoformat()),
        _listen("A", "a3", (now - timedelta(days=1)).isoformat()),
    ]
    _inject(monkeypatch, listens)

    exit_code = main_module.main(["sync-albums", "--dry-run"])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert re.search(_line("Last 7 Days", 1, "A"), out)
    assert re.search(_line("Last 30 Days", 1, "A"), out)
    assert re.search(_line("Last 90 Days", 1, "A"), out)


def test_sync_albums_dry_run_no_albums(monkeypatch, capsys) -> None:
    now = datetime.now(UTC)
    listens = [_listen("A", "a1", (now - timedelta(days=1)).isoformat())]
    _inject(monkeypatch, listens)

    exit_code = main_module.main(["sync-albums", "--dry-run"])

    assert exit_code == 0
    assert "No albums found in any window." in capsys.readouterr().out


def test_sync_albums_dry_run_top_limits_albums(monkeypatch, capsys) -> None:
    now = datetime.now(UTC)
    listens = [
        _listen("A", "a1", (now - timedelta(days=1)).isoformat()),
        _listen("A", "a2", (now - timedelta(days=1)).isoformat()),
        _listen("A", "a3", (now - timedelta(days=1)).isoformat()),
        _listen("B", "b1", (now - timedelta(days=2)).isoformat()),
        _listen("B", "b2", (now - timedelta(days=2)).isoformat()),
        _listen("B", "b3", (now - timedelta(days=2)).isoformat()),
    ]
    _inject(monkeypatch, listens)

    exit_code = main_module.main(["sync-albums", "--dry-run", "--top", "1"])

    assert exit_code == 0
    out = capsys.readouterr().out
    # With shuffled order, --top 1 could pick either A or B
    assert re.search(r"\[dry-run\] Songipy/Albums/Last 7 Days .* \(1 album\): [AB]", out)
    assert not re.search(r"\(2 albums\)", out)


def test_sync_albums_reads_only_max_window(monkeypatch) -> None:
    cutoffs: list[str] = []
    _inject(monkeypatch, [], cutoffs)

    before = datetime.now(UTC)
    assert main_module.main(["sync-albums", "--dry-run"]) == 0
    after = datetime.now(UTC)

    assert len(cutoffs) == 1
    cutoff = picker_logic.parse_iso_timestamp(cutoffs[0])
    assert cutoff is not None
    # Ninety days (the widest ALBUM_WINDOWS entry) plus one day of slack.
    elapsed = after - cutoff
    slack = (after - before) + timedelta(milliseconds=1)
    assert timedelta(days=91) - timedelta(milliseconds=1) <= elapsed <= timedelta(days=91) + slack
    assert cutoffs[0].endswith("Z")
    assert cutoffs[0][-4:-1].isdigit()


class _RecordingSpotify:
    """Records album-tracklist fetches and playlist writes."""

    def __init__(self) -> None:
        self.album_tracks_calls: list[str] = []
        self.created: list[str] = []
        self.added: list[tuple[str, list[str]]] = []

    def album_tracks(self, album_id: str, limit: int = 50, offset: int = 0) -> dict:
        self.album_tracks_calls.append(album_id)
        return {"items": [{"uri": f"spotify:track:{album_id}-{offset}"}], "next": None}

    def user_playlist_create(self, user_id: str, name: str, public: bool) -> dict:
        self.created.append(name)
        return {"id": f"pl-{len(self.created)}"}

    def playlist_add_items(self, playlist_id: str, uris: list[str]) -> dict:
        self.added.append((playlist_id, list(uris)))
        return {}


def test_create_album_playlists_fetches_each_tracklist_once() -> None:
    now = datetime.now(UTC)
    listens = [_listen("A", f"a{i}", (now - timedelta(days=1)).isoformat()) for i in range(3)]
    windows = [albums.WindowSpec(*window) for window in config.ALBUM_WINDOWS]
    plans = albums.group_albums_by_window(listens, windows, config.MIN_TRACKS_PER_ALBUM, now=now)

    spotify = _RecordingSpotify()
    tracks_cache: dict[str, list[str]] = {}
    main_module._create_album_playlists(spotify, plans, {"A": "album-A"}, tracks_cache, user_id="u")

    # A qualifies for Last 7 / 30 / 90 Days: one fetch serves all windows.
    assert len([plan for plan in plans if plan.albums]) == 3
    assert spotify.album_tracks_calls == ["album-A"]
    assert len(spotify.created) == 3


class _ResolveAlbumSpotify:
    """A fake that maps a single's URI and an album's URIs to releases."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def tracks(self, uris: list[str]) -> dict:
        self.batches.append(list(uris))
        items = []
        for uri in uris:
            if uri == "spotify:track:single0":
                album_id, total_tracks = "dead-single", 1
            else:
                album_id, total_tracks = "dead-album", 10
            items.append(
                {
                    "uri": uri,
                    "album": {
                        "id": album_id,
                        "name": "Dead Company",
                        "artists": [{"name": "Artist"}],
                        "images": [],
                        "total_tracks": total_tracks,
                    },
                }
            )
        return {"tracks": items}


def test_resolve_album_ids_picks_dominant_release() -> None:
    now = datetime.now(UTC)
    # A 1-track single was played first; the 10-track album owns most of the
    # entry's distinct URIs and must win.
    listens = [
        _listen("Dead Company", "spotify:track:single0", (now - timedelta(days=2)).isoformat())
    ]
    listens += [
        _listen("Dead Company", f"spotify:track:album{i}", (now - timedelta(days=1)).isoformat())
        for i in range(10)
    ]
    windows = [albums.WindowSpec(*window) for window in config.ALBUM_WINDOWS]
    plans = albums.group_albums_by_window(listens, windows, config.MIN_TRACKS_PER_ALBUM, now=now)

    spotify = _ResolveAlbumSpotify()
    resolved = main_module._resolve_album_ids(plans, spotify)

    assert resolved == {"Dead Company": "dead-album"}
    # Resolution used the grouping's track_uris (no raw-listen rescan needed).
    assert len(spotify.batches) == 1
    assert set(spotify.batches[0]) == {
        "spotify:track:single0",
        *(f"spotify:track:album{i}" for i in range(10)),
    }
