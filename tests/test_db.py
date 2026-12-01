from __future__ import annotations

import sqlite3

import pytest

from app.db import (
    COLUMNS,
    Database,
    all_listens_ordered,
    create_schema,
    latest_listens,
    listen_stats_by_uri,
    listens_since,
    upsert_listens,
)


@pytest.fixture
def db() -> Database:
    database = Database("sqlite:///:memory:")
    create_schema(database)
    return database


def _row(played_at: str, track_uri: str, name: str = "Track") -> dict:
    return {
        "played_at": played_at,
        "track_uri": track_uri,
        "track_name": name,
        "artist_name": "Artist",
        "album_name": "Album",
        "context_uri": None,
        "ms_played": 60000,
        "skipped": 0,
    }


def test_upsert_is_idempotent(db: Database) -> None:
    row = _row("2026-09-14T12:30:45.000Z", "spotify:track:1")

    assert upsert_listens(db, [row]) == 1
    assert upsert_listens(db, [row]) == 0


def test_upsert_returns_number_inserted(db: Database) -> None:
    rows = [
        _row("2026-09-14T12:00:00.000Z", "spotify:track:1"),
        _row("2026-09-14T12:01:00.000Z", "spotify:track:2"),
    ]
    assert upsert_listens(db, rows) == 2
    assert upsert_listens(db, rows + rows) == 0


def test_upsert_skips_rows_without_key(db: Database) -> None:
    assert upsert_listens(db, [{"played_at": None, "track_uri": "x"}]) == 0
    assert upsert_listens(db, [{"played_at": "2026-01-01T00:00:00Z", "track_uri": None}]) == 0


def test_latest_listens_orders_descending(db: Database) -> None:
    upsert_listens(
        db,
        [
            _row("2026-09-14T12:00:00.000Z", "spotify:track:1"),
            _row("2026-09-14T12:02:00.000Z", "spotify:track:3"),
            _row("2026-09-14T12:01:00.000Z", "spotify:track:2"),
        ],
    )

    latest = latest_listens(db, limit=2)

    assert [row["track_uri"] for row in latest] == ["spotify:track:3", "spotify:track:2"]
    assert latest[0]["track_name"] == "Track"


def test_all_listens_ordered_is_ascending(db: Database) -> None:
    upsert_listens(
        db,
        [
            _row("2026-09-14T12:02:00.000Z", "spotify:track:3"),
            _row("2026-09-14T12:00:00.000Z", "spotify:track:1"),
        ],
    )

    ordered = all_listens_ordered(db)

    assert [row["track_uri"] for row in ordered] == ["spotify:track:1", "spotify:track:3"]


def test_listens_since_filters(db: Database) -> None:
    upsert_listens(
        db,
        [
            _row("2026-09-14T12:00:00.000Z", "spotify:track:1"),
            _row("2026-09-14T12:05:00.000Z", "spotify:track:2"),
        ],
    )

    rows = listens_since(db, "2026-09-14T12:00:00.000Z")

    assert [row["track_uri"] for row in rows] == ["spotify:track:2"]


def test_listen_stats_by_uri_counts_and_sums(db: Database) -> None:
    upsert_listens(
        db,
        [
            _row("2026-09-14T12:00:00.000Z", "spotify:track:1"),
            _row("2026-09-14T12:01:00.000Z", "spotify:track:1"),
            _row("2026-09-14T12:02:00.000Z", "spotify:track:2"),
        ],
    )

    stats = listen_stats_by_uri(db)

    assert stats == {
        "spotify:track:1": {"play_count": 2, "ms_played_total": 120000},
        "spotify:track:2": {"play_count": 1, "ms_played_total": 60000},
    }


def test_listen_stats_by_uri_handles_null_ms_played(db: Database) -> None:
    row = _row("2026-09-14T12:00:00.000Z", "spotify:track:1")
    row["ms_played"] = None
    upsert_listens(db, [row])

    stats = listen_stats_by_uri(db)

    assert stats["spotify:track:1"]["play_count"] == 1
    assert stats["spotify:track:1"]["ms_played_total"] == 0


def test_listen_stats_by_uri_empty(db: Database) -> None:
    assert listen_stats_by_uri(db) == {}


# --- stale-connection reconnect -----------------------------------------


def _file_db(tmp_path) -> Database:
    """File-backed SQLite so data survives a reconnect (unlike :memory:)."""
    database = Database(f"sqlite:///{tmp_path / 'stale.db'}")
    create_schema(database)
    return database


def _close_underneath(database: Database) -> None:
    """Simulate the server closing our idle connection (cache not cleared)."""
    conn = database._conn
    assert conn is not None
    conn.close()


def test_stale_connection_read_reconnects_and_keeps_data(tmp_path) -> None:
    database = _file_db(tmp_path)
    upsert_listens(database, [_row("2026-09-14T12:00:00.000Z", "spotify:track:1")])
    _close_underneath(database)

    rows = all_listens_ordered(database)

    assert [row["track_uri"] for row in rows] == ["spotify:track:1"]


def test_stale_connection_upsert_and_commit_reconnect(tmp_path) -> None:
    database = _file_db(tmp_path)
    upsert_listens(database, [_row("2026-09-14T12:00:00.000Z", "spotify:track:1")])
    _close_underneath(database)

    inserted = upsert_listens(database, [_row("2026-09-14T12:01:00.000Z", "spotify:track:2")])

    assert inserted == 1
    assert [row["track_uri"] for row in all_listens_ordered(database)] == [
        "spotify:track:1",
        "spotify:track:2",
    ]


def test_stale_connection_create_schema_and_commit_reconnect(tmp_path) -> None:
    database = _file_db(tmp_path)
    _close_underneath(database)

    create_schema(database)  # must not raise
    database.commit()  # must not raise

    assert all_listens_ordered(database) == []


def test_sql_errors_are_not_masked_by_reconnect(tmp_path) -> None:
    database = Database(f"sqlite:///{tmp_path / 'empty.db'}")  # no create_schema

    # "no such table" is an OperationalError in SQLite, but it is not a stale
    # connection: the reconnect-and-retry path must not turn it into success.
    with pytest.raises(sqlite3.OperationalError):
        all_listens_ordered(database)


# --- Postgres idle-in-transaction ---------------------------------------


class _FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.closed = False

    def execute(self, sql: str, params: list) -> None:
        self.sql = sql
        self.params = params

    def fetchall(self) -> list[dict]:
        return self._rows

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class _FakePostgresConn:
    """Minimal psycopg-like connection recording transaction control."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.rollbacks = 0
        self.commits = 0
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.rows)

    def rollback(self) -> None:
        self.rollbacks += 1

    def commit(self) -> None:
        self.commits += 1

    def close(self) -> None:
        self.closed = True


def test_read_query_rolls_back_to_end_postgres_transaction() -> None:
    database = Database("postgresql://user:pass@localhost/songipy")
    conn = _FakePostgresConn([{"track_uri": "spotify:track:1"}])
    database._conn = conn  # bypass the real psycopg driver

    rows = all_listens_ordered(database)

    assert rows == [{"track_uri": "spotify:track:1"}]
    assert conn.rollbacks == 1
    assert conn.commits == 0  # reads never commit or hand out a lingering txn


# --- Postgres bulk upsert ------------------------------------------------


class _BulkCopy:
    def __init__(self, rows: list[list]) -> None:
        self._rows = rows

    def __enter__(self) -> _BulkCopy:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def write_row(self, row: list) -> None:
        self._rows.append(row)


class _BulkCursor:
    """Minimal psycopg-like cursor for the staging-table upsert flow."""

    def __init__(self, insert_rowcount: int | None) -> None:
        self._insert_rowcount = insert_rowcount
        self.rowcount = 0
        self.executed: list[str] = []
        self.copy_sql: str | None = None
        self.copied: list[list] = []

    def __enter__(self) -> _BulkCursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def execute(self, sql: str, params: object = None) -> None:
        self.executed.append(sql)
        if sql.startswith("INSERT INTO listens"):
            self.rowcount = self._insert_rowcount

    def copy(self, sql: str) -> _BulkCopy:
        self.copy_sql = sql
        return _BulkCopy(self.copied)


class _BulkConn:
    def __init__(self, insert_rowcount: int | None) -> None:
        self.cursor_obj = _BulkCursor(insert_rowcount)
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self) -> _BulkCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def test_placeholder_matches_backend() -> None:
    assert Database("postgresql://user:pass@localhost/songipy").placeholder == "%s"
    assert Database("sqlite:///:memory:").placeholder == "?"


def test_backend_detected_from_url_scheme() -> None:
    for url in ("postgresql://user:pass@host/db", "postgres://user:pass@host/db"):
        assert Database(url).backend == "postgresql"
    for url in ("sqlite:///local.db", "sqlite:///:memory:", ":memory:"):
        assert Database(url).backend == "sqlite"


def test_postgres_bulk_upsert_uses_staging_copy_and_rowcount() -> None:
    database = Database("postgresql://user:pass@localhost/songipy")
    conn = _BulkConn(insert_rowcount=2)
    database._conn = conn
    rows = [
        _row("2026-09-14T12:00:00.000Z", "spotify:track:1"),
        _row("2026-09-14T12:01:00.000Z", "spotify:track:2"),
    ]

    assert upsert_listens(database, rows) == 2

    cursor = conn.cursor_obj
    assert cursor.executed[0] == (
        "CREATE TEMP TABLE _staging_listens (LIKE listens) ON COMMIT DROP"
    )
    assert cursor.copy_sql == (
        "COPY _staging_listens "
        "(played_at, track_uri, track_name, artist_name, album_name, context_uri, "
        "ms_played, skipped) FROM STDIN"
    )
    assert cursor.copied == [[row.get(column) for column in COLUMNS] for row in rows]
    assert cursor.executed[1].startswith("INSERT INTO listens (played_at, track_uri,")
    assert "ON CONFLICT (played_at, track_uri) DO NOTHING" in cursor.executed[1]
    assert conn.commits == 1
    assert conn.rollbacks == 0


def test_postgres_bulk_upsert_null_rowcount_returns_zero() -> None:
    database = Database("postgresql://user:pass@localhost/songipy")
    conn = _BulkConn(insert_rowcount=None)
    database._conn = conn

    inserted = upsert_listens(database, [_row("2026-09-14T12:00:00.000Z", "spotify:track:1")])

    assert inserted == 0
    assert conn.commits == 1


# --- schema consistency --------------------------------------------------


def test_columns_match_schema_ddl(db: Database) -> None:
    info = db.connect().execute("PRAGMA table_info(listens)").fetchall()
    assert tuple(row["name"] for row in info) == COLUMNS
