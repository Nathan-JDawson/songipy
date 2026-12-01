"""Local web app: pick recently-listened albums and generate a Spotify playlist.

This module owns the FastAPI app and its routes; all pure logic lives in
``picker_logic``. Network calls go through the injected ``spotify_factory`` and
the local DB is injected via ``create_app(db=...)`` so tests can run against
in-memory SQLite and a monkeypatched Spotify client.

The password gate (``PICKER_PASSWORD``) is deliberately an *inconvenience* gate
for a trusted LAN, not real security: plain HTTP, a session cookie, constant-time
password compare only. It exists to keep casual visitors from generating
playlists on your account; anyone on the LAN who knows the URL and the password
can use it. Set it empty to disable the gate entirely.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import spotipy
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from starlette.types import ASGIApp, Receive, Scope, Send

from app import api, auth, config, library, picker_logic, playlists
from app import db as db_module

logger = logging.getLogger(__name__)

COOKIE_NAME = "picker_session"

_HTML_DIR = Path(__file__).resolve().parent / "static"

# Hard bound on saved-album paging: 40 pages × 50 items is far more than any
# "newly added in window" listing needs, and keeps a misbehaving API (one that
# ignores ``offset`` and always sets ``next``) from looping forever.
_MAX_SAVED_ALBUM_PAGES = 40

# Widest picker window (90 days) plus one day of slack: reads older than this
# can never contribute to any window, so they are filtered out in SQL instead of
# being loaded (200k rows ≈ 60 MB per request) and re-filtered in Python.
_MAX_LISTEN_AGE_DAYS = 91

LOGIN_FORM = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Songipy Picker</title>
    <style>
      body { font-family: system-ui, sans-serif; display: flex; align-items: center;
             justify-content: center; min-height: 100vh; margin: 0; background: #121212;
             color: #fff; }
      form { background: #181818; padding: 2rem; border-radius: 8px; width: 280px; }
      label { display: block; margin-bottom: .5rem; }
      input { width: 100%; padding: .5rem; box-sizing: border-box; border-radius: 4px;
              border: 1px solid #333; }
      button { margin-top: 1rem; width: 100%; padding: .6rem; border: 0; border-radius: 4px;
               background: #1db954; color: #fff; font-weight: 600; cursor: pointer; }
    </style>
  </head>
  <body>
    <form method="post" action="login" id="login-form">
      <h1>Songipy Picker</h1>
      <label for="password">Password</label>
      <input type="password" id="password" name="password" autofocus
             autocomplete="current-password">
      <button type="submit">Unlock</button>
    </form>
    <script>
      // Post back to the page's current mount point (e.g. "/" or "/picker/")
      // regardless of whether a reverse proxy strips the prefix.
      (function () {
        var path = location.pathname;
        var base = path.endsWith("/") ? path : path + "/";
        document.getElementById("login-form").action = base + "login";
      })();
    </script>
  </body>
</html>
"""


def _load_picker_html() -> str:
    """Return the picker page markup from ``static/picker.html``."""
    path = _HTML_DIR / "picker.html"
    return path.read_text(encoding="utf-8")


# --- password gate -------------------------------------------------------


def _sign(nonce: str, password: str | None) -> str:
    """Sign a nonce with the picker password as the HMAC key."""
    secret = (password or "").encode()
    return hmac.new(secret, nonce.encode(), hashlib.sha256).hexdigest()


def _valid_token(token: str, password: str | None) -> bool:
    """Return True if *token* carries a valid ``nonce:signature`` signature."""
    if ":" not in token:
        return False
    nonce, sig = token.split(":", 1)
    return hmac.compare_digest(sig, _sign(nonce, password))


def _require_auth(request: Request, password: str | None) -> None:
    """FastAPI dependency: 401 unless the request carries a valid session cookie.

    When *password* is None/empty the gate is disabled entirely.
    """
    if not password:
        return
    token = request.cookies.get(COOKIE_NAME)
    if not token or not _valid_token(token, password):
        raise HTTPException(status_code=401, detail="Not authenticated")


# --- Spotify / DB wiring (injectable for tests) --------------------------


def _open_default_db() -> db_module.Database:
    database = db_module.Database(config.get_database_url())
    db_module.create_schema(database)
    return database


def _default_spotify_factory() -> Any:
    """Return a Spotify client supporting both interactive cache and refresh token."""
    settings = config.get_settings()
    if settings.spotify_refresh_token:
        return auth.get_client_from_refresh_token(auth.SCOPES_ALL)
    return auth.get_local_spotify(auth.SCOPES_ALL)


def _album_row_fields(album: dict) -> tuple[str, str | None]:
    """Return the ``(artist, cover_url)`` row fields from a resolved album dict."""
    artist = ", ".join(a.get("name", "") for a in (album.get("artists") or []) if a.get("name"))
    images = album.get("images") or []
    cover_url = images[0].get("url") if images else None
    return artist, cover_url


def _fetch_recent_saved_albums(
    spotify: Any, *, window_days: int, now: datetime | None = None
) -> list[dict]:
    """Return raw ``current_user_saved_albums`` items inside the window.

    Spotify returns saved albums ordered by ``added_at`` descending, so the
    first item outside the window (or with a missing/unparseable ``added_at``)
    lets us stop paging early instead of walking the whole library. Paging is
    also bounded by ``_MAX_SAVED_ALBUM_PAGES`` (and by the API's ``total`` when
    present), so an API that ignores ``offset`` and always sets ``next`` cannot
    loop forever.
    """
    items: list[dict] = []
    offset = 0
    pages = 0
    while pages < _MAX_SAVED_ALBUM_PAGES:
        pages += 1
        page = api.call_with_retry(
            spotify.current_user_saved_albums, limit=library.PAGE_SIZE, offset=offset
        )
        page_items = page.get("items", [])
        if not page_items:
            break
        for item in page_items:
            if not picker_logic.added_at_in_window(
                item.get("added_at"), window_days=window_days, now=now
            ):
                return items
            items.append(item)
        offset += len(page_items)
        total = page.get("total")
        if isinstance(total, int) and offset >= total:
            break
        if not page.get("next"):
            break
    return items


def _fetch_album_track_objects(spotify: Any, album_id: str) -> list[dict]:
    """Return an album's full tracklist (disc-aware) as lightweight objects."""
    tracks: list[dict] = []
    offset = 0
    while True:
        page = api.call_with_retry(
            spotify.album_tracks, album_id, limit=library.PAGE_SIZE, offset=offset
        )
        items = page.get("items", [])
        if not items:
            break
        for track in items:
            if not track or not track.get("uri"):
                continue
            artist = ", ".join(
                a.get("name", "") for a in (track.get("artists") or []) if a.get("name")
            )
            tracks.append(
                {
                    "uri": track["uri"],
                    "name": track.get("name") or "",
                    "artist": artist,
                    "disc_number": track.get("disc_number"),
                    "track_number": track.get("track_number"),
                }
            )
        offset += len(items)
        if not page.get("next"):
            break
    return tracks


# --- FastAPI app ---------------------------------------------------------


class GenerateRequest(BaseModel):
    title: str
    album_ids: list[str]


def _normalize_prefix(raw: str | None) -> str:
    """Return a canonical mount prefix such as ``/picker``; ``""`` disables it."""
    if not raw:
        return ""
    prefix = raw.strip()
    if not prefix or prefix == "/":
        return ""
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    return prefix.rstrip("/")


class _NormalizePathMiddleware:
    """Normalize the mount prefix and trailing slashes before routing.

    A reverse proxy (Tailscale Serve, in production) may or may not strip the
    mount prefix before forwarding, so ``/picker/api/albums`` and
    ``/api/albums`` must both reach the same routes. This rewrites a matching
    prefix away from ``scope["path"]`` and records it (idempotently) in
    ``root_path`` so redirects point back at the external mount point.

    Non-root paths also lose trailing slashes so ``/api/albums/`` matches the
    canonical route directly instead of Starlette issuing a 307 whose
    ``Location`` drops the mount prefix and escapes the proxy.
    """

    def __init__(self, app: ASGIApp, prefix: str) -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "") or ""
        raw_path = scope.get("raw_path")
        root_path = scope.get("root_path", "") or ""
        changed = False

        if self.prefix and (path == self.prefix or path.startswith(self.prefix + "/")):
            path = path[len(self.prefix) :] or "/"
            if raw_path is not None:
                raw_path = raw_path[len(self.prefix) :] or b"/"
            # Idempotent: an upstream proxy may already have set root_path to
            # the mount prefix, which must not become "/picker/picker".
            root = root_path.rstrip("/")
            if not root.endswith(self.prefix):
                root += self.prefix
            root_path = root
            changed = True

        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/") or "/"
            if raw_path is not None:
                raw_path = raw_path.rstrip(b"/") or b"/"
            changed = True

        if changed:
            scope = dict(scope)
            scope["path"] = path
            scope["root_path"] = root_path
            if raw_path is not None:
                scope["raw_path"] = raw_path
        await self.app(scope, receive, send)


def _mount_root(request: Request) -> str:
    """Return the request's external mount prefix (``""`` at the root)."""
    return (request.scope.get("root_path") or "").rstrip("/")


def _referer_path(referer: str | None) -> str | None:
    """Return a safe page path from a ``Referer`` header, or ``None``.

    The value is only ever used as a relative redirect path, so a cross-host
    Referer is fine (some proxies rewrite ``Host``). Scheme-relative (``//…``)
    and backslash forms are rejected because browsers normalize them into
    protocol-relative URLs.
    """
    if not referer or referer.startswith("//"):
        return None
    path = urlsplit(referer).path
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return None
    return path


def _redirect_target(request: Request) -> str:
    """Return the page URL to land on after login/logout.

    Prefer the mount prefix recorded by :class:`_NormalizePathMiddleware`. When
    a proxy stripped the prefix before forwarding we cannot see it, so fall back
    to the ``Referer`` (the page that submitted the form), and finally to ``/``.
    """
    root = _mount_root(request)
    if root:
        return f"{root}/"
    return _referer_path(request.headers.get("referer")) or "/"


def create_app(
    *,
    db: db_module.Database | None = None,
    spotify_factory: Callable[[], Any] | None = None,
    password: str | None = None,
    prefix: str | None = None,
    saved_albums_cache_ttl: float = 120.0,
    album_metadata_cache_ttl: float = 120.0,
    track_cache_ttl: float = 120.0,
) -> FastAPI:
    """Build the picker FastAPI app.

    *db* defaults to the configured production/dev database; pass an in-memory
    SQLite ``Database`` in tests. *spotify_factory* defaults to the real client;
    pass a lambda returning a fake in tests.

    *password* overrides the ``PICKER_PASSWORD`` gate for this app instance:
    pass ``""`` to disable the gate or a value to enable it regardless of the
    environment. ``None`` (the default) keeps the ambient behavior: the gate is
    enabled iff ``PICKER_PASSWORD`` is set.

    *prefix* overrides the ``PICKER_URL_PREFIX`` mount prefix (default
    ``/picker``): routes then answer both at ``/`` and under ``<prefix>/``.
    Pass ``""`` to disable prefix handling for this app instance; ``None`` (the
    default) keeps the ambient ``PICKER_URL_PREFIX`` value.

    *saved_albums_cache_ttl* seconds caches the raw saved-albums pages per window
    so window switching doesn't refetch the library; ``<= 0`` disables caching.

    *album_metadata_cache_ttl* seconds caches resolved track -> album metadata
    (``/api/albums`` is called on every window switch); ``<= 0`` disables it.

    *track_cache_ttl* seconds caches fetched album tracklists, shared by the
    preview (``/api/albums/{id}/tracks``) and Generate routes so a previewed
    album is never fetched twice; ``<= 0`` disables caching.
    """
    database = db if db is not None else _open_default_db()
    spotify_factory = spotify_factory or _default_spotify_factory
    spotify_client: Any | None = None

    def get_spotify() -> Any:
        """Return the app's single Spotify client, building it on first use.

        Creating a client from a refresh token performs an OAuth token exchange
        (network POST + token-cache write), so one client is reused for the
        app's lifetime. Spotipy refreshes the token itself when it expires.
        """
        nonlocal spotify_client
        if spotify_client is None:
            spotify_client = spotify_factory()
        return spotify_client

    settings = config.get_settings()
    gate_password = password if password is not None else settings.picker_password
    mount_prefix = _normalize_prefix(prefix if prefix is not None else settings.picker_url_prefix)
    # album id -> (monotonic fetch time, track objects)
    track_cache: dict[str, tuple[float, list[dict]]] = {}
    # window -> (monotonic fetch time, raw saved-album items)
    saved_albums_cache: dict[int, tuple[float, list[dict]]] = {}
    # track URI -> (monotonic fetch time, resolved album dict or None)
    track_album_cache: dict[str, tuple[float, dict | None]] = {}

    def cached_saved_albums(spotify: Any, window: int) -> list[dict]:
        if saved_albums_cache_ttl > 0:
            cached = saved_albums_cache.get(window)
            if cached is not None and time.monotonic() - cached[0] < saved_albums_cache_ttl:
                return cached[1]
        fetched = _fetch_recent_saved_albums(spotify, window_days=window)
        if saved_albums_cache_ttl > 0:
            saved_albums_cache[window] = (time.monotonic(), fetched)
        return fetched

    def cached_track_albums(spotify: Any, track_uris: list[str]) -> dict[str, dict]:
        """Resolve track URIs to album dicts, reusing per-URI cache entries."""
        resolved: dict[str, dict] = {}
        missing: list[str] = []
        now = time.monotonic()
        for uri in dict.fromkeys(track_uris):
            cached = track_album_cache.get(uri)
            if (
                album_metadata_cache_ttl > 0
                and cached is not None
                and now - cached[0] < album_metadata_cache_ttl
            ):
                if cached[1] is not None:
                    resolved[uri] = cached[1]
            else:
                missing.append(uri)
        if missing:
            fetched = library.resolve_track_to_album_map(spotify, missing)
            if album_metadata_cache_ttl > 0:
                fetched_at = time.monotonic()
                for uri in missing:
                    # Negative results are cached too, so unresolvable tracks
                    # don't trigger a refetch on every window switch.
                    track_album_cache[uri] = (fetched_at, fetched.get(uri))
            resolved.update(fetched)
        return resolved

    def _album_tracks_cached(spotify: Any, album_id: str) -> list[dict]:
        """Return an album's tracklist, reusing a recent fetch when cached."""
        if track_cache_ttl > 0:
            cached = track_cache.get(album_id)
            if cached is not None and time.monotonic() - cached[0] < track_cache_ttl:
                return cached[1]
        tracks = _fetch_album_track_objects(spotify, album_id)
        if track_cache_ttl > 0:
            track_cache[album_id] = (time.monotonic(), tracks)
        return tracks

    app = FastAPI(title="Songipy Album Picker")
    app.add_middleware(_NormalizePathMiddleware, prefix=mount_prefix)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> str:
        if gate_password:
            token = request.cookies.get(COOKIE_NAME)
            if not token or not _valid_token(token, gate_password):
                return LOGIN_FORM
        return _load_picker_html()

    @app.post("/login")
    def login(request: Request, password: str = Form(...)) -> RedirectResponse:
        expected = gate_password or ""
        if not expected or not hmac.compare_digest(password.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="Invalid password")
        nonce = secrets.token_hex(16)
        token = f"{nonce}:{_sign(nonce, gate_password)}"
        response = RedirectResponse(_redirect_target(request), status_code=303)
        response.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax")
        return response

    @app.post("/logout")
    def logout(request: Request) -> RedirectResponse:
        response = RedirectResponse(_redirect_target(request), status_code=303)
        response.delete_cookie(COOKIE_NAME)
        return response

    @app.get("/api/albums")
    def api_albums(window: int = 30, request: Request = None) -> dict:
        _require_auth(request, gate_password)
        window = window if window in (7, 30, 90) else 30
        cutoff = picker_logic.format_iso_millis(
            datetime.now(UTC) - timedelta(days=_MAX_LISTEN_AGE_DAYS)
        )
        listens = db_module.listens_since(database, cutoff)
        entries = picker_logic.group_recent_albums(
            listens,
            window_days=window,
            min_distinct_tracks=config.MIN_TRACKS_PER_ALBUM,
        )
        spotify = get_spotify()
        # Resolve the union of every entry's played tracks once, then pick the
        # release that owns the most of each entry's distinct URIs. Releases
        # can share an album name, so a single representative track can land on
        # the wrong (shorter) release.
        track_to_album = cached_track_albums(
            spotify, [uri for entry in entries for uri in entry.track_uris]
        )
        listened_rows: list[dict] = []
        seen: set[str] = set()
        for entry in entries:
            meta = picker_logic.pick_dominant_album(entry.track_uris, track_to_album)
            album_id = meta["id"] if meta else entry.key
            if album_id in seen:
                continue  # dedupe by Spotify album id
            seen.add(album_id)
            if meta:
                track_count = meta["total_tracks"] or entry.track_count
                name = meta["name"] or entry.name
                artist, cover_url = _album_row_fields(meta)
            else:
                track_count = entry.track_count
                name = entry.name
                artist = ""
                cover_url = None
            listened_rows.append(
                {
                    "album_id": album_id,
                    "name": name,
                    "artist": artist,
                    "cover_url": cover_url,
                    "track_count": track_count,
                    "last_played_at": entry.last_played_at,
                    "added_at": None,
                    "source": "listened",
                    "resolvable": meta is not None,
                    "recency_at": entry.last_played_at,
                }
            )

        library_rows = [
            {
                "album_id": saved.album_id,
                "name": saved.name,
                "artist": saved.artist,
                "cover_url": saved.cover_url,
                "track_count": saved.total_tracks or 0,
                "last_played_at": None,
                "added_at": saved.added_at,
                "source": "library",
                "resolvable": True,
                "recency_at": saved.added_at,
            }
            for saved in picker_logic.group_saved_albums(
                cached_saved_albums(spotify, window), window_days=window
            )
        ]

        rows = picker_logic.merge_rows_by_recency(listened_rows, library_rows)
        return {"albums": rows}

    @app.get("/api/albums/{album_id}/tracks")
    def api_album_tracks(album_id: str, request: Request = None) -> dict:
        _require_auth(request, gate_password)
        try:
            tracks = _album_tracks_cached(get_spotify(), album_id)
        except spotipy.SpotifyException:
            # An unresolvable id (e.g. a name-key fallback row) would otherwise
            # surface as an unhandled 500; tell the page the preview is gone.
            raise HTTPException(status_code=404, detail="album tracks unavailable") from None
        return {"tracks": tracks}

    @app.post("/api/generate")
    def api_generate(body: GenerateRequest, request: Request = None) -> dict:
        _require_auth(request, gate_password)
        title = body.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="title is required")
        if not body.album_ids:
            raise HTTPException(status_code=400, detail="no albums selected")
        spotify = get_spotify()
        # Resolve every tracklist BEFORE creating anything: an unusable album id
        # would otherwise leave a stranded empty playlist behind.
        track_lists: list[list[dict]] = [
            _album_tracks_cached(spotify, album_id) for album_id in body.album_ids
        ]
        track_uris = picker_logic.flatten_album_tracks(track_lists)
        if not track_uris:
            raise HTTPException(status_code=400, detail="no tracks resolved")
        user_id = api.call_with_retry(spotify.me)["id"]
        # NOTE: picks are intentionally NOT prefixed with `Songipy/`, so
        # `organize` won't file them and `prune` won't clean them up. They are
        # user-curated one-offs, not generated artifacts.
        playlist_id = playlists.create_playlist(spotify, title, user_id=user_id)
        playlists.add_tracks(spotify, playlist_id, track_uris)
        return {
            "playlist_id": playlist_id,
            "url": f"https://open.spotify.com/playlist/{playlist_id}",
            "track_count": len(track_uris),
        }

    return app
