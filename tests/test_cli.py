"""CLI-level tests (no Playwright/FastAPI import, no live services)."""

import subprocess
import sys

import app.__main__ as main_module


class _FakeSpotify:
    def __init__(self, user_id: str, playlists: list[dict]) -> None:
        self._user_id = user_id
        self._playlists = playlists

    def me(self) -> dict:
        return {"id": self._user_id}

    def current_user_playlists(self, limit: int = 50) -> dict:
        return {"items": self._playlists, "next": None}


def _playlist(name: str, uri: str, owner: str) -> dict:
    return {"name": name, "uri": uri, "owner": {"id": owner}}


def test_collect_playlist_targets_skips_non_owned_playlists() -> None:
    name = "Songipy/Albums/Last 7 Days — 2026-01-01 00:00"
    owned = _playlist(name, "spotify:playlist:owned", "me")
    other = _playlist(name, "spotify:playlist:other", "someone-else")
    noisy = _playlist("Songipy/messy/name", "spotify:playlist:noisy", "someone-else")
    spotify = _FakeSpotify("me", [other, noisy, owned])

    targets, uri_by_name, unrecognized = main_module._collect_playlist_targets(spotify)

    assert [target.name for target in targets] == [name]
    assert uri_by_name == {name: "spotify:playlist:owned"}
    assert unrecognized == []  # non-owned playlists are not reported either


def test_subcommands_define_dry_run_and_top_directly() -> None:
    parser = main_module.build_parser()

    default = parser.parse_args(["sync-albums"])
    assert default.dry_run is False
    assert default.top is None

    explicit = parser.parse_args(["sync-albums", "--dry-run", "--top", "3"])
    assert explicit.dry_run is True
    assert explicit.top == 3

    assert parser.parse_args(["prune"]).dry_run is False
    assert parser.parse_args(["organize"]).dry_run is False


def test_importing_cli_does_not_load_browser_or_web_deps() -> None:
    code = (
        "import sys; import app.__main__; "
        "assert 'playwright.sync_api' not in sys.modules; "
        "assert 'fastapi' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_format_played_at_uses_canonical_utc_format() -> None:
    assert main_module._format_played_at(None) == "?"
    assert main_module._format_played_at("2026-09-14T12:30:45Z") == "2026-09-14T12:30:45.000Z"
    # Offset-less (naive) input is treated as UTC instead of local time.
    assert main_module._format_played_at("2026-09-14T12:30:45") == "2026-09-14T12:30:45.000Z"
    assert main_module._format_played_at("not-a-date") == "not-a-date"
