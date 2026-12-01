import re

import pytest

from app import config


def test_make_playlist_name_albums_folder_shape() -> None:
    name = config.make_playlist_name("albums", "Last 7 Days")
    assert name.startswith("Songipy/Albums/")
    assert re.fullmatch(
        r"^Songipy/Albums/Last 7 Days — \d{4}-\d{2}-\d{2} \d{2}:\d{2}$",
        name,
    )


def test_make_playlist_name_genre_folder_shape() -> None:
    name = config.make_playlist_name("genre", "hip hop")
    assert name.startswith("Songipy/Genres/")
    assert re.fullmatch(
        r"^Songipy/Genres/hip hop — \d{4}-\d{2}-\d{2} \d{2}:\d{2}$",
        name,
    )


def test_make_playlist_name_unknown_kind_raises() -> None:
    with pytest.raises(ValueError, match="unknown playlist kind"):
        config.make_playlist_name("bogus", "label")


def test_make_playlist_name_no_root_prefix(monkeypatch) -> None:
    monkeypatch.setattr(config, "PLAYLIST_ROOT", "")
    name = config.make_playlist_name("albums", "Last 7 Days")
    assert name.startswith("Albums/Last 7 Days — ")
    assert not name.startswith("Songipy/")


def test_env_int_default_when_unset(monkeypatch) -> None:
    monkeypatch.delenv("TEST_INT", raising=False)
    assert config._env_int("TEST_INT", 7) == 7


def test_env_int_parses_value(monkeypatch) -> None:
    monkeypatch.setenv("TEST_INT", "12")
    assert config._env_int("TEST_INT", 7) == 12


def test_env_int_invalid_falls_back(monkeypatch) -> None:
    monkeypatch.setenv("TEST_INT", "not-a-number")
    assert config._env_int("TEST_INT", 7) == 7


def test_env_choice_default_when_unset(monkeypatch) -> None:
    monkeypatch.delenv("TEST_CHOICE", raising=False)
    assert config._env_choice("TEST_CHOICE", "b", ("a", "b", "c")) == "b"


def test_env_choice_normalizes_and_validates(monkeypatch) -> None:
    monkeypatch.setenv("TEST_CHOICE", "  A ")
    assert config._env_choice("TEST_CHOICE", "b", ("a", "b", "c")) == "a"


def test_env_choice_invalid_falls_back(monkeypatch) -> None:
    monkeypatch.setenv("TEST_CHOICE", "zzz")
    assert config._env_choice("TEST_CHOICE", "b", ("a", "b", "c")) == "b"


def test_genre_track_selection_default(monkeypatch) -> None:
    monkeypatch.delenv("GENRE_TRACK_SELECTION", raising=False)
    assert config.genre_track_selection() == "listened"


def test_genre_track_selection_env_override(monkeypatch) -> None:
    monkeypatch.setenv("GENRE_TRACK_SELECTION", "popular")
    assert config.genre_track_selection() == "popular"


def test_genre_track_selection_invalid_falls_back(monkeypatch) -> None:
    monkeypatch.setenv("GENRE_TRACK_SELECTION", "bogus")
    assert config.genre_track_selection() == "listened"


def test_genre_max_tracks_per_album_default(monkeypatch) -> None:
    monkeypatch.delenv("GENRE_MAX_TRACKS_PER_ALBUM", raising=False)
    assert config.genre_max_tracks_per_album() == 5


def test_genre_max_tracks_per_album_env_override(monkeypatch) -> None:
    monkeypatch.setenv("GENRE_MAX_TRACKS_PER_ALBUM", "3")
    assert config.genre_max_tracks_per_album() == 3


def test_genre_max_tracks_per_album_invalid_falls_back(monkeypatch) -> None:
    monkeypatch.setenv("GENRE_MAX_TRACKS_PER_ALBUM", "many")
    assert config.genre_max_tracks_per_album() == 5


def test_genre_max_tracks_per_album_clamps_to_one(monkeypatch) -> None:
    monkeypatch.setenv("GENRE_MAX_TRACKS_PER_ALBUM", "0")
    assert config.genre_max_tracks_per_album() == 1
    monkeypatch.setenv("GENRE_MAX_TRACKS_PER_ALBUM", "-3")
    assert config.genre_max_tracks_per_album() == 1


# --- Settings / DATABASE_URL ---------------------------------------------


def test_get_settings_maps_env_to_fields(monkeypatch) -> None:
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "client-id")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:9999/callback")
    monkeypatch.setenv("SPOTIFY_REFRESH_TOKEN", "refresh-token")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///local.db")
    monkeypatch.setenv("SPOTIFY_TOKEN_CACHE", "/tmp/token.json")
    monkeypatch.setenv("SPOTIFY_CHROME_PROFILE", "/tmp/profile")
    monkeypatch.setenv("SPOTIFY_CHROME_CHANNEL", "msedge")
    monkeypatch.setenv("SPOTIFY_USERNAME", "account")
    monkeypatch.setenv("FOLDER_SYNC_HEADLESS", "yes")
    monkeypatch.setenv("PICKER_PASSWORD", "secret")
    monkeypatch.setenv("PICKER_URL_PREFIX", "/apps/picker")

    assert config.get_settings() == config.Settings(
        spotify_client_id="client-id",
        spotify_redirect_uri="http://127.0.0.1:9999/callback",
        spotify_refresh_token="refresh-token",
        database_url="sqlite:///local.db",
        token_cache_path="/tmp/token.json",
        spotify_chrome_profile="/tmp/profile",
        spotify_chrome_channel="msedge",
        spotify_username="account",
        folder_sync_headless=True,
        picker_password="secret",
        picker_url_prefix="/apps/picker",
    )


def test_get_settings_empty_optional_values_become_none(monkeypatch) -> None:
    monkeypatch.setenv("SPOTIFY_CHROME_CHANNEL", "")
    monkeypatch.setenv("SPOTIFY_USERNAME", "")
    monkeypatch.setenv("PICKER_PASSWORD", "")
    monkeypatch.setenv("FOLDER_SYNC_HEADLESS", "0")

    settings = config.get_settings()

    assert settings.spotify_chrome_channel is None
    assert settings.spotify_username is None
    assert settings.picker_password is None
    assert settings.folder_sync_headless is False


def test_get_settings_defaults(monkeypatch) -> None:
    monkeypatch.delenv("SPOTIFY_REDIRECT_URI", raising=False)
    monkeypatch.delenv("PICKER_URL_PREFIX", raising=False)

    settings = config.get_settings()

    assert settings.spotify_redirect_uri == config.DEFAULT_REDIRECT_URI
    assert settings.picker_url_prefix == "/picker"


def test_get_database_url_returns_env_value(monkeypatch) -> None:
    for url in ("postgresql://user:pass@host/db", "sqlite:///local.db", ":memory:"):
        monkeypatch.setenv("DATABASE_URL", url)
        assert config.get_database_url() == url


def test_get_database_url_missing_raises(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL is not set"):
        config.get_database_url()
