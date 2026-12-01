"""Canonical ISO-8601 UTC parsing/formatting for listen timestamps.

Listen rows are keyed by ``(played_at, track_uri)`` and window filtering compares
``played_at`` strings in SQL, so the writers share one canonical format here:
``YYYY-MM-DDTHH:MM:SS.mmmZ``.
"""

from __future__ import annotations

from datetime import UTC, datetime


def parse_iso_utc(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC ``datetime``.

    Tolerates a trailing ``Z`` (``datetime.fromisoformat`` understands
    ``+00:00`` but not ``Z``) and assumes offset-less input is UTC. Returns
    ``None`` when the string cannot be parsed.
    """
    if value.endswith("Z"):
        value = f"{value[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def format_iso_millis(value: datetime) -> str:
    """Render *value* as the canonical ``YYYY-MM-DDTHH:MM:SS.mmmZ`` UTC string."""
    utc = value.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def normalize_played_at(value: str) -> str:
    """Return *value* in the canonical format, or unchanged when unparseable.

    Normalizing at write time keeps the ``(played_at, track_uri)`` dedupe key
    stable across producers (poll vs import). Rows stored before this change
    keep their old format; that is harmless because string ordering is still
    chronological and reads use a 91-day cutoff with a day of slack.
    """
    parsed = parse_iso_utc(value)
    if parsed is None:
        return value
    return format_iso_millis(parsed)
