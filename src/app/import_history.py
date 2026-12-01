"""Parse Spotify 'Download your data' exports into normalized listen rows.

Only 2023+ exports are supported: each row must carry ``spotify_track_uri``.
Earlier exports (``trackName``/``artistName``/``msPlayed``) have no track URI,
so they cannot satisfy the ``(played_at, track_uri)`` key and are skipped.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import zipfile
from collections.abc import Iterator
from pathlib import Path

from app import config
from app.db import Database, upsert_listens
from app.timestamps import normalize_played_at

logger = logging.getLogger(__name__)

EXPORT_PATTERNS: tuple[str, ...] = (
    "Streaming_History_Audio_*.json",
    "StreamingHistory_music_*.json",
    "Streaming_History_Video_*.json",
)

# Rows are upserted in batches so a large export is never held in memory as one
# list (the generator reads one JSON file at a time).
IMPORT_BATCH_SIZE = 10_000


def _matches_export(name: str) -> bool:
    base = Path(name).name
    return any(fnmatch.fnmatch(base, pattern) for pattern in EXPORT_PATTERNS)


def _iter_payloads(path: Path) -> Iterator[list[dict]]:
    if path.is_dir():
        for pattern in EXPORT_PATTERNS:
            for file in sorted(path.rglob(pattern)):
                yield json.loads(file.read_text(encoding="utf-8"))
    elif path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if _matches_export(name):
                    with archive.open(name) as handle:
                        yield json.load(handle)


def parse_entry(entry: dict) -> dict | None:
    """Map one raw export entry to a listen row, or ``None`` if filtered out."""
    played_at = entry.get("ts")
    if not played_at:
        return None

    track_uri = entry.get("spotify_track_uri")
    if not track_uri:
        # Pre-2023 exports use the legacy key names and carry no track URI, so
        # they cannot be imported; this is the single skip path for them.
        logger.debug("skipping export row without spotify_track_uri (pre-2023 format)")
        return None

    ms_played = entry.get("ms_played")
    if ms_played is not None and ms_played < config.MIN_MS_PLAYED:
        return None
    if entry.get("skipped"):
        return None

    return {
        "played_at": normalize_played_at(played_at),
        "track_uri": track_uri,
        "track_name": entry.get("master_metadata_track_name"),
        "artist_name": entry.get("master_metadata_album_artist_name"),
        "album_name": entry.get("master_metadata_album_album_name"),
        "context_uri": entry.get("context"),
        "ms_played": ms_played,
        "skipped": 0,
    }


def _iter_rows(export_path: Path) -> Iterator[dict]:
    for payload in _iter_payloads(export_path):
        for entry in payload:
            row = parse_entry(entry)
            if row is not None:
                yield row


def iter_export_rows(path: str | Path) -> Iterator[dict]:
    """Yield normalized rows from a directory or ``.zip`` export.

    The path is validated eagerly (``FileNotFoundError``), but rows are produced
    lazily, one JSON file at a time, so the export is never materialized whole.
    """
    export_path = Path(path)
    if not export_path.exists():
        raise FileNotFoundError(f"export path does not exist: {export_path}")
    return _iter_rows(export_path)


def parse_export(path: str | Path) -> list[dict]:
    """Read every matching JSON file in ``path`` (a directory or .zip).

    Convenience wrapper for tests and small exports; ``import_export`` streams
    instead.
    """
    return list(iter_export_rows(path))


def import_export(path: str | Path, db: Database, *, batch_size: int = IMPORT_BATCH_SIZE) -> int:
    """Stream an export into ``db`` in batches, returning the number of new listens."""
    inserted = 0
    batch: list[dict] = []
    for row in iter_export_rows(path):
        batch.append(row)
        if len(batch) >= batch_size:
            inserted += upsert_listens(db, batch)
            batch = []
    if batch:
        inserted += upsert_listens(db, batch)
    return inserted
