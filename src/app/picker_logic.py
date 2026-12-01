"""Pure logic for the interactive album picker (no network, no FastAPI imports).

Everything here is a plain function over plain dicts/listens so it can be unit
tested without a live Spotify client or database.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

MAX_ALBUMS = 50


def album_identity(listen: dict) -> str:
    """Return the identity key grouping a listen into an album.

    Mirrors ``app.albums.album_identity``: the cached ``album_name`` string when
    present, else the track URI. The picker keeps its own copy so this module
    stays fully standalone.
    """
    album_name = listen.get("album_name")
    if album_name:
        return album_name
    return listen.get("track_uri") or ""


def parse_iso_timestamp(ts: str) -> datetime | None:
    """Parse an ISO-8601 timestamp, tolerating a trailing ``Z`` UTC marker.

    ``datetime.fromisoformat`` understands ``+00:00`` but not a trailing ``Z``
    (as written by the poll/import writers), so translate ``Z`` first.
    Offset-less timestamps are assumed to be UTC.
    """
    if ts.endswith("Z"):
        ts = f"{ts[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def format_iso_millis(ts: datetime) -> str:
    """Format *ts* like stored listen timestamps: ``YYYY-MM-DDTHH:MM:SS.mmmZ``.

    The poll writer stores UTC ISO strings with millisecond precision (imports
    may omit them); formatting read cutoffs the same way keeps string
    comparisons in SQL correct.
    """
    utc = ts.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def added_at_in_window(
    added_at: str | None, *, window_days: int, now: datetime | None = None
) -> bool:
    """Return True when *added_at* falls inside the last *window_days* days."""
    if not added_at:
        return False
    parsed = parse_iso_timestamp(added_at)
    if parsed is None:
        return False
    if now is None:
        now = datetime.now(UTC)
    return parsed >= now - timedelta(days=window_days)


@dataclass(frozen=True)
class AlbumEntry:
    """A recently-listened album candidate for the picker."""

    key: str  # grouping identity (album name, else track URI)
    name: str
    track_uris: frozenset[str]  # distinct track URIs heard within the window
    track_count: int  # distinct DB track count in window (≠ Spotify total)
    last_played_at: str  # max played_at in window (original ISO string)


@dataclass(frozen=True)
class SavedAlbumEntry:
    """A saved-library album whose ``added_at`` falls inside the window."""

    album_id: str
    name: str
    artist: str  # ", "-joined artist names (empty if none)
    cover_url: str | None
    total_tracks: int | None  # album["total_tracks"]
    added_at: str  # original ISO string, used as recency key


def group_recent_albums(
    listens: list[dict],
    *,
    window_days: int,
    min_distinct_tracks: int,
    now: datetime | None = None,
) -> list[AlbumEntry]:
    """Derive the picker's album rows from listen rows.

    Only listens within the last *window_days* days (per ``played_at``) count.
    An album qualifies when at least *min_distinct_tracks* distinct track URIs
    were played inside the window. Entries are sorted by most-recent
    ``played_at`` descending and capped at ``MAX_ALBUMS``. ``now`` is injectable
    for tests; it defaults to the current UTC time.
    """
    if now is None:
        now = datetime.now(UTC)
    cutoff = now - timedelta(days=window_days)

    grouped: dict[str, dict[str, Any]] = {}
    for listen in listens:
        played_at = listen.get("played_at")
        if not played_at:
            continue
        parsed = parse_iso_timestamp(played_at)
        if parsed is None or parsed < cutoff:
            continue
        key = album_identity(listen)
        if not key:
            continue
        entry = grouped.setdefault(key, {})
        entry.setdefault("name", listen.get("album_name") or "")
        track_uri = listen.get("track_uri")
        if track_uri:
            entry.setdefault("track_uris", set()).add(track_uri)
        if parsed >= entry.get("last_played_at_parsed", datetime.min.replace(tzinfo=UTC)):
            entry["last_played_at_parsed"] = parsed
            entry["last_played_at"] = played_at

    qualifying = [
        (entry["last_played_at_parsed"], key, entry)
        for key, entry in grouped.items()
        if len(entry.get("track_uris", set())) >= min_distinct_tracks
    ]
    qualifying.sort(key=lambda item: item[0], reverse=True)

    return [
        AlbumEntry(
            key=key,
            name=entry["name"],
            track_uris=frozenset(entry["track_uris"]),
            track_count=len(entry["track_uris"]),
            last_played_at=entry["last_played_at"],
        )
        for _, key, entry in qualifying[:MAX_ALBUMS]
    ]


def pick_dominant_album(
    track_uris: Iterable[str], track_to_album: Mapping[str, dict]
) -> dict | None:
    """Return the album release owning the most distinct played track URIs.

    Several Spotify releases can share one album *name* (e.g. a 1-track single
    and a 10-track album). Grouping listens by name merges them, so resolving
    only the first-seen "representative" track can land on the wrong, shorter
    release. Instead, count how many DISTINCT input URIs each album owns (a URI
    belongs to at most one album) and return the winning album dict.

    Ties are broken by higher ``total_tracks``, then by lexicographically
    smaller ``id`` so the choice is deterministic. Returns ``None`` when no
    input URI resolves to an album.
    """
    counts: dict[str, int] = {}
    albums: dict[str, dict] = {}
    for uri in set(track_uris):
        album = track_to_album.get(uri)
        if not album:
            continue
        album_id = album.get("id")
        if not album_id:
            continue
        albums.setdefault(album_id, album)
        counts[album_id] = counts.get(album_id, 0) + 1

    if not counts:
        return None
    winner_id = min(
        counts,
        key=lambda album_id: (
            -counts[album_id],
            -_to_int(albums[album_id].get("total_tracks"), 0),
            album_id,
        ),
    )
    return albums[winner_id]


def group_saved_albums(
    items: list[dict], *, window_days: int, now: datetime | None = None
) -> list[SavedAlbumEntry]:
    """Derive picker album rows from saved-album wrapper items.

    Each item is the ``current_user_saved_albums`` shape: ``{"added_at": ...,
    "album": {...}}``. Items without an album id or with an ``added_at``
    outside the window are dropped. Entries are sorted by ``added_at``
    descending (stable); no cap is applied here — the merge step caps.
    """
    if now is None:
        now = datetime.now(UTC)
    entries: list[SavedAlbumEntry] = []
    for item in items:
        album = item.get("album") or {}
        album_id = album.get("id")
        if not album_id:
            continue
        added_at = item.get("added_at")
        if not added_at_in_window(added_at, window_days=window_days, now=now):
            continue
        images = album.get("images") or []
        cover_url = images[0].get("url") if images else None
        artist = ", ".join(a.get("name", "") for a in (album.get("artists") or []) if a.get("name"))
        entries.append(
            SavedAlbumEntry(
                album_id=album_id,
                name=album.get("name") or "",
                artist=artist,
                cover_url=cover_url,
                total_tracks=album.get("total_tracks"),
                added_at=added_at,
            )
        )
    entries.sort(
        key=lambda entry: parse_iso_timestamp(entry.added_at) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return entries


def merge_rows_by_recency(
    listened_rows: list[dict],
    library_rows: list[dict],
    *,
    limit: int = MAX_ALBUMS,
) -> list[dict]:
    """Merge listened and library rows, dedupe by album id, and sort by recency.

    Listened rows win on conflict: a library row is dropped when its album id
    already appears among the listened rows. Each input row must carry an
    internal ``recency_at`` (``last_played_at`` or ``added_at``); rows are
    sorted by that timestamp descending (unparseable last, stable), capped at
    *limit*, and the internal key is stripped from the returned rows.
    """
    merged: list[dict] = []
    seen: set[str] = set()
    for row in [*listened_rows, *library_rows]:
        album_id = row.get("album_id")
        if not album_id or album_id in seen:
            continue
        seen.add(album_id)
        merged.append(dict(row))
    merged.sort(
        key=lambda row: (
            parse_iso_timestamp(row.get("recency_at") or "") or datetime.min.replace(tzinfo=UTC)
        ),
        reverse=True,
    )
    merged = merged[:limit]
    for row in merged:
        row.pop("recency_at", None)
    return merged


def _to_int(value: Any, default: int) -> int:
    """Coerce ``value`` to an int, falling back to ``default`` on bad input."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _track_order_key(pair: tuple[int, Any]) -> tuple[int, int]:
    """Ordering key for one track within an album: (disc_number, track_number).

    Items may be full track objects (dicts with ``disc_number``/``track_number``)
    or plain URI strings (no disc metadata); the index is the tie-breaker so the
    API's original order is preserved when the metadata is missing.
    """
    index, track = pair
    if not isinstance(track, dict):
        return (1, index + 1)
    disc = _to_int(track.get("disc_number"), 1)
    number = _to_int(track.get("track_number"), index + 1)
    return (disc, number)


def flatten_album_tracks(track_lists: list[list[Any]]) -> list[str]:
    """Flatten per-album track lists into one ordered URI list.

    Albums keep the order they appear in *track_lists*. Within an album the
    tracks are stably sorted by ``(disc_number, track_number)`` (disc-aware);
    items that are plain URI strings keep the order they were returned in.

    Tracks are deliberately NOT deduplicated across albums: the same track
    appearing on two selected albums (e.g. a deluxe edition and its standard
    release) is included twice, once per album — matching the albums the user
    chose. Spotify allows duplicate tracks in a playlist.
    """
    flattened: list[str] = []
    for album_tracks in track_lists:
        indexed = list(enumerate(album_tracks))
        indexed.sort(key=_track_order_key)
        for _, track in indexed:
            uri = track["uri"] if isinstance(track, dict) else track
            if uri:
                flattened.append(uri)
    return flattened
