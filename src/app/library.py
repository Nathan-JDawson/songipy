"""Helpers for paginating the user's saved library and album tracks."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from typing import Any

from app import api

logger = logging.getLogger(__name__)

PAGE_SIZE = 50
TRACKS_BATCH = 50

# Hard bound on pagination for every walk in this module: 40 pages × 50 items
# is far more than any real library/album needs, and keeps a misbehaving API
# (one that ignores ``offset`` and always sets ``next``) from looping forever.
_MAX_PAGES = 40


def iter_saved_tracks(spotify: Any, *, limit: int | None = None) -> Iterator[dict]:
    """Yield every saved track object (not the wrapper) for the current user.

    When *limit* is given, stop after yielding that many tracks (the underlying
    API pagination is also stopped early). Paging is bounded by ``_MAX_PAGES``
    so an API that ignores ``offset`` and always sets ``next`` terminates.
    """
    yielded = 0
    offset = 0
    pages = 0
    while pages < _MAX_PAGES:
        pages += 1
        page = api.call_with_retry(
            spotify.current_user_saved_tracks, limit=PAGE_SIZE, offset=offset
        )
        items = page.get("items", [])
        if not items:
            break
        for item in items:
            track = item.get("track")
            if track:
                yield track
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
        offset += len(items)
        if not page.get("next"):
            break


def get_album_tracks(spotify: Any, album_id: str) -> list[str]:
    """Return all track URIs of an album, in the order Spotify returns them.

    Paging is bounded by ``_MAX_PAGES`` so an API that ignores ``offset`` and
    always sets ``next`` terminates.
    """
    uris: list[str] = []
    offset = 0
    pages = 0
    while pages < _MAX_PAGES:
        pages += 1
        page = api.call_with_retry(spotify.album_tracks, album_id, limit=PAGE_SIZE, offset=offset)
        items = page.get("items", [])
        if not items:
            break
        uris.extend(track["uri"] for track in items)
        offset += len(items)
        if not page.get("next"):
            break
    return uris


def resolve_track_to_album_map(spotify: Any, track_uris: Iterable[str]) -> dict[str, dict]:
    """Map each distinct track URI to its album object, in batches of 50.

    The value is a trimmed album dict with the fields the picker needs:
    ``id``, ``name``, ``artists``, ``images`` and ``total_tracks``. Tracks that
    Spotify cannot resolve (``None`` entries) and albums without an ``id`` are
    skipped, so callers can treat a missing URI as "unresolved".

    Several releases can share one album *name* (e.g. a single and an album);
    the returned map preserves the release each track actually belongs to so a
    caller can pick the dominant one.
    """
    result: dict[str, dict] = {}
    unique_uris = list(dict.fromkeys(track_uris))
    for start in range(0, len(unique_uris), TRACKS_BATCH):
        batch = unique_uris[start : start + TRACKS_BATCH]
        response = api.call_with_retry(spotify.tracks, batch)
        for track in response.get("tracks", []):
            if not track or not track.get("uri"):
                continue
            album = track.get("album") or {}
            if not album.get("id"):
                continue
            result[track["uri"]] = {
                "id": album["id"],
                "name": album.get("name") or "",
                "artists": album.get("artists") or [],
                "images": album.get("images") or [],
                "total_tracks": album.get("total_tracks"),
            }
    return result
