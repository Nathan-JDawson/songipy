"""Tests for the canonical timestamp helpers."""

from datetime import UTC, datetime, timedelta, timezone

from app.timestamps import format_iso_millis, normalize_played_at, parse_iso_utc


def test_parse_accepts_z_marker() -> None:
    parsed = parse_iso_utc("2026-09-14T12:30:45Z")
    assert parsed == datetime(2026, 9, 14, 12, 30, 45, tzinfo=UTC)


def test_parse_accepts_explicit_utc_offset() -> None:
    parsed = parse_iso_utc("2026-09-14T12:30:45+00:00")
    assert parsed == datetime(2026, 9, 14, 12, 30, 45, tzinfo=UTC)


def test_parse_accepts_fractional_seconds() -> None:
    parsed = parse_iso_utc("2026-09-14T12:30:45.123Z")
    assert parsed == datetime(2026, 9, 14, 12, 30, 45, 123000, tzinfo=UTC)


def test_parse_assumes_utc_for_naive_input() -> None:
    parsed = parse_iso_utc("2026-09-14T12:30:45")
    assert parsed is not None
    assert parsed.tzinfo == UTC


def test_parse_preserves_non_utc_offset() -> None:
    parsed = parse_iso_utc("2026-09-14T14:30:45+02:00")
    assert parsed == datetime(2026, 9, 14, 12, 30, 45, tzinfo=UTC)


def test_parse_returns_none_for_bad_input() -> None:
    assert parse_iso_utc("not-a-date") is None
    assert parse_iso_utc("") is None


def test_format_renders_millisecond_utc() -> None:
    value = datetime(2026, 9, 14, 12, 30, 45, 123456, tzinfo=UTC)
    assert format_iso_millis(value) == "2026-09-14T12:30:45.123Z"


def test_format_zero_pads_milliseconds_and_converts_to_utc() -> None:
    value = datetime(2026, 9, 14, 14, 30, 45, 5000, tzinfo=timezone(timedelta(hours=2)))
    assert format_iso_millis(value) == "2026-09-14T12:30:45.005Z"


def test_normalize_played_at_canonicalizes_and_keeps_bad_values() -> None:
    assert normalize_played_at("2026-09-14T12:30:45Z") == "2026-09-14T12:30:45.000Z"
    assert normalize_played_at("2026-09-14T14:30:45.5+02:00") == "2026-09-14T12:30:45.500Z"
    assert normalize_played_at("not-a-date") == "not-a-date"
    assert normalize_played_at("") == ""
