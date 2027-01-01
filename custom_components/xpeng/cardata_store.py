"""The local XPENG data store: one SQLite file, written by the integration.

What this is for
----------------
The integration already receives everything the car reports - state of charge,
odometer, speed, position, charge power, temperatures - and keeps only the last
frame of it. This module is the durable half: a small SQLite database under the
config directory that holds

* ``samples``  - throttled telemetry rows (one per 30s driving, 60s charging,
  15min parked), the raw material for anything derived;
* ``trips`` / ``trip_points`` and ``charges`` / ``charge_points`` - derived,
  rebuilt idempotently from samples so a rule change does not need a migration;
* ``daily`` - per-day rollups, also derived;
* ``vehicles`` - name, model and usable pack size per VIN.

Design rules worth keeping
--------------------------
* **Nothing here imports Home Assistant.** Every function is plain Python, so
  the schema, the upserts and the pruning can be tested without an HA install.
* **Derived tables are replaceable.** A trip or charge id is
  ``<kind>:<vin>:<started_at>``, so rebuilding a window replaces rows instead of
  duplicating them, and a late-arriving sample repairs the day it belongs to.
* **WAL, one writer.** Readers (the HTTP views) and the recorder share the file
  through separate connections in WAL mode. A busy timeout is set because a
  panel read must wait for a batch insert, not fail.
* **Retention never touches derived rows.** Pruning samples after the retention
  window keeps a year of trips and charges in a few hundred kilobytes; the raw
  1 Hz material is the only thing that grows without bound.
"""
from __future__ import annotations

import os
import pathlib
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Sequence

#: Bumped when a change needs new DDL. Existing files are migrated forward.
SCHEMA_VERSION = 7


class StoreError(RuntimeError):
    """Base error for a store that cannot be used as asked."""


class StoreUnavailableError(StoreError):
    """The store file does not exist (or cannot be opened) for reading."""


class SchemaVersionError(StoreError):
    """The file carries a schema newer than this integration understands."""


#: Columns every current-schema table must have. ``CREATE TABLE IF NOT EXISTS``
#: alone cannot repair an older table, so a migration is only certified after
#: this check (issue #84).
_REQUIRED_COLUMNS: dict[str, frozenset[str]] = {
    "samples": frozenset({
        "vin", "ts", "soc", "range_km", "odometer_km", "speed_kmh", "power_kw",
        "lat", "lon", "heading", "charging", "plugged", "shift", "xguard",
        "trunk_power", "hvac", "hvac_kind", "keep_warm", "cabin_c", "outside_c",
        "tyre_fl", "tyre_fr", "tyre_rl", "tyre_rr", "charge_usage_kwh",
        "charge_added_range_km", "charge_time_ms", "source",
    }),
    "trips": frozenset({
        "id", "vin", "started_at", "ended_at", "distance_km", "duration_s",
        "moving_s", "energy_kwh", "soc_start", "soc_end", "odometer_start",
        "odometer_end", "max_speed_kmh", "avg_speed_kmh", "start_lat",
        "start_lon", "end_lat", "end_lon", "points", "regen_kwh",
        "pack_temp_min", "pack_temp_max", "pack_temp_mean", "energy_coverage",
        "max_long_accel", "min_long_accel", "max_lateral_accel",
        "max_steer_angle", "track_source", "origin",
    }),
    "charges": frozenset({
        "id", "vin", "started_at", "ended_at", "energy_kwh", "soc_start",
        "soc_end", "range_start_km", "range_end_km", "peak_power_kw",
        "avg_power_kw", "duration_s", "is_dc", "odometer_km", "cost",
        "currency", "start_lat", "start_lon", "estimated", "energy_input_kwh",
        "pack_volt_start", "pack_volt_end", "pack_volt_min", "pack_volt_max",
        "pack_volt_mean", "pack_temp_min", "pack_temp_max", "coverage",
        "implied_pack_kwh", "origin",
    }),
    "imports": frozenset({
        "id", "filename", "imported_at", "trips", "charges", "skipped",
        "archive", "seconds", "error", "digest",
    }),
}

#: Seconds a reader waits on a writer before giving up. A batch insert is small
#: and frequent, so anything beyond this means a real problem worth raising.
BUSY_TIMEOUT_MS = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vehicles (
    vin       TEXT PRIMARY KEY,
    name      TEXT,
    model     TEXT,
    capacity_kwh REAL,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS samples (
    vin         TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    soc         REAL,
    range_km    REAL,
    odometer_km REAL,
    speed_kmh   REAL,
    power_kw    REAL,
    lat         REAL,
    lon         REAL,
    heading     REAL,
    charging    INTEGER,
    plugged     INTEGER,
    shift       TEXT,
    -- Parked-drain causes. NULL means the frame did not say, which is not the
    -- same as "off"; the park analysis counts only what was reported.
    xguard      INTEGER,
    trunk_power INTEGER,
    hvac        INTEGER,
    hvac_kind   TEXT,
    keep_warm   INTEGER,
    cabin_c     REAL,
    outside_c   REAL,
    tyre_fl     REAL,
    tyre_fr     REAL,
    tyre_rl     REAL,
    tyre_rr     REAL,
    charge_usage_kwh REAL,
    charge_added_range_km REAL,
    charge_time_ms REAL,
    source      TEXT,
    PRIMARY KEY (vin, ts)
) WITHOUT ROWID;

-- A wake is a full-state frame after a quiet gap: the car booted its telemetry
-- after being asleep. ``source`` says whether this integration asked for it
-- (the watchdog, a button, the active cadence) or the car woke on its own.
CREATE TABLE IF NOT EXISTS wakes (
    vin        TEXT NOT NULL,
    ts         INTEGER NOT NULL,
    kind       TEXT,
    bytes      INTEGER,
    soc        REAL,
    mode       INTEGER,
    source     TEXT,
    query_kind TEXT,
    gap_s      INTEGER,
    PRIMARY KEY (vin, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS trips (
    id             TEXT PRIMARY KEY,
    vin            TEXT NOT NULL,
    started_at     INTEGER NOT NULL,
    ended_at       INTEGER NOT NULL,
    distance_km    REAL NOT NULL DEFAULT 0,
    duration_s     INTEGER NOT NULL DEFAULT 0,
    moving_s       INTEGER NOT NULL DEFAULT 0,
    energy_kwh     REAL,
    soc_start      REAL,
    soc_end        REAL,
    odometer_start REAL,
    odometer_end   REAL,
    max_speed_kmh  REAL,
    avg_speed_kmh  REAL,
    start_lat      REAL,
    start_lon      REAL,
    end_lat        REAL,
    end_lon        REAL,
    points         INTEGER NOT NULL DEFAULT 0,
    regen_kwh      REAL,
    pack_temp_min  REAL,
    pack_temp_max  REAL,
    pack_temp_mean REAL,
    energy_coverage REAL,
    max_long_accel REAL,
    min_long_accel REAL,
    max_lateral_accel REAL,
    max_steer_angle REAL,
    track_source   TEXT,
    origin         TEXT NOT NULL DEFAULT 'live'
);
CREATE INDEX IF NOT EXISTS trips_vin_start ON trips(vin, started_at);

CREATE TABLE IF NOT EXISTS trip_points (
    trip_id   TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    lat       REAL,
    lon       REAL,
    speed_kmh REAL,
    soc       REAL,
    PRIMARY KEY (trip_id, ts)
);

CREATE TABLE IF NOT EXISTS charges (
    id             TEXT PRIMARY KEY,
    vin            TEXT NOT NULL,
    started_at     INTEGER NOT NULL,
    ended_at       INTEGER NOT NULL,
    energy_kwh     REAL NOT NULL DEFAULT 0,
    soc_start      REAL,
    soc_end        REAL,
    range_start_km REAL,
    range_end_km   REAL,
    peak_power_kw  REAL,
    avg_power_kw   REAL,
    duration_s     INTEGER NOT NULL DEFAULT 0,
    is_dc          INTEGER NOT NULL DEFAULT 0,
    odometer_km    REAL,
    cost           REAL,
    currency       TEXT,
    start_lat      REAL,
    start_lon      REAL,
    estimated      INTEGER NOT NULL DEFAULT 0,
    energy_input_kwh REAL,
    pack_volt_start REAL,
    pack_volt_end   REAL,
    pack_volt_min   REAL,
    pack_volt_max   REAL,
    pack_volt_mean  REAL,
    pack_temp_min   REAL,
    pack_temp_max   REAL,
    coverage        REAL,
    implied_pack_kwh REAL,
    origin         TEXT NOT NULL DEFAULT 'live'
);
CREATE INDEX IF NOT EXISTS charges_vin_start ON charges(vin, started_at);

CREATE TABLE IF NOT EXISTS charge_points (
    charge_id TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    power_kw  REAL,
    soc       REAL,
    PRIMARY KEY (charge_id, ts)
);

CREATE TABLE IF NOT EXISTS daily (
    vin         TEXT NOT NULL,
    day         TEXT NOT NULL,
    distance_km REAL NOT NULL DEFAULT 0,
    energy_kwh  REAL NOT NULL DEFAULT 0,
    charge_kwh  REAL NOT NULL DEFAULT 0,
    trips       INTEGER NOT NULL DEFAULT 0,
    charges     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (vin, day)
);

CREATE TABLE IF NOT EXISTS export_samples (
    vin     TEXT NOT NULL,
    ts      INTEGER NOT NULL,
    dataset TEXT NOT NULL,
    data    TEXT NOT NULL,
    PRIMARY KEY (vin, ts, dataset)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS imports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    filename    TEXT NOT NULL,
    imported_at INTEGER NOT NULL,
    trips       INTEGER NOT NULL DEFAULT 0,
    charges     INTEGER NOT NULL DEFAULT 0,
    skipped     INTEGER NOT NULL DEFAULT 0,
    archive     INTEGER NOT NULL DEFAULT 0,
    seconds     REAL NOT NULL DEFAULT 0,
    error       TEXT,
    digest      TEXT
);
"""

SAMPLE_COLUMNS: tuple[str, ...] = (
    "vin", "ts", "soc", "range_km", "odometer_km", "speed_kmh", "power_kw",
    "lat", "lon", "heading", "charging", "plugged", "shift", "xguard",
    "trunk_power", "hvac", "hvac_kind", "keep_warm", "cabin_c", "outside_c",
    "tyre_fl", "tyre_fr", "tyre_rl", "tyre_rr",
    "charge_usage_kwh", "charge_added_range_km", "charge_time_ms", "source",
)


def connect(path: str, *, readonly: bool = False) -> sqlite3.Connection:
    """Open the store in WAL mode with a bounded wait for the writer.

    ``readonly`` opens an existing file with ``mode=ro``: no file is created,
    no journal-mode pragma is written and no metadata is initialised (issue
    #85). A missing file is a distinct error, not an empty history.
    """
    if readonly:
        if not os.path.exists(path):
            raise StoreUnavailableError(f"Cardata store does not exist: {path}")
        uri = pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only=ON")
        return conn
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    try:
        # Setting the journal mode needs a moment of exclusivity. Another
        # connection (the recorder while an import runs) can hold it, and the
        # file is already WAL - losing this race is not an error.
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _existing_schema_version(conn: sqlite3.Connection) -> int | None:
    """Read the metadata version without creating anything; None if absent."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if has_meta is None:
        return None
    raw = _get_meta(conn, "schema_version")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _add_column(conn: sqlite3.Connection, statement: str) -> None:
    """Run an ALTER, accepting only the confirmed duplicate-column answer.

    Issue #84: catching every OperationalError certified a failed migration.
    A transient failure must propagate; the caller rolls the transaction back
    and the next open retries it.
    """
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as err:
        if "duplicate column name" in str(err).lower():
            return
        raise


def _columns(conn: sqlite3.Connection, table: str) -> set[str] | None:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if not rows:
        return None
    return {str(row[1]) for row in rows}


def _validate_schema(conn: sqlite3.Connection) -> None:
    """Refuse to certify a schema that lacks any current column (issue #84)."""
    for table, required in _REQUIRED_COLUMNS.items():
        have = _columns(conn, table)
        if have is None:
            raise StoreError(f"Cardata schema is missing the {table!r} table")
        missing = sorted(required - have)
        if missing:
            raise StoreError(
                f"Cardata schema table {table!r} is missing columns: "
                + ", ".join(missing)
            )


def init_db(conn: sqlite3.Connection) -> None:
    """Create or migrate the schema. Safe to call on every open.

    A migration runs in one transaction and the version only advances after
    the resulting schema validates. A file whose schema is newer than this
    integration understands is refused without touching its metadata (issue
    #84).
    """
    existing = _existing_schema_version(conn)
    if existing is not None and existing > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Cardata schema version {existing} is newer than this integration "
            f"supports ({SCHEMA_VERSION}); refusing to modify it"
        )
    conn.executescript(SCHEMA)
    version = _get_meta(conn, "schema_version")
    try:
        current = int(version) if version is not None else SCHEMA_VERSION
    except (TypeError, ValueError):
        current = 0
    if current > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Cardata schema version {current} is newer than this integration "
            f"supports ({SCHEMA_VERSION}); refusing to modify it"
        )
    # When wake recording began. Wakes are derived from the frame stream, not
    # from the samples, so there is no row that dates the start; without this a
    # store with no wakes in it looks like a store that cannot record them.
    wakes_since = _get_meta(conn, "wakes_since")
    migrate = version is None or current < SCHEMA_VERSION
    if not migrate and wakes_since is not None:
        # Even a version that claims to be current must actually have its
        # columns; a previously swallowed ALTER must not stay hidden.
        _validate_schema(conn)
        return
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if current < SCHEMA_VERSION:
            _upgrade(conn, current)
        _validate_schema(conn)
        if migrate:
            _set_meta(conn, "schema_version", str(SCHEMA_VERSION))
        if wakes_since is None:
            _set_meta(conn, "wakes_since", str(int(time.time())))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _upgrade(conn: sqlite3.Connection, from_version: int) -> None:
    """Add the columns a database written by an older schema lacks.

    ``CREATE TABLE IF NOT EXISTS`` never alters an existing table, so a store
    created by 0.7.0 has no ``origin``/``regen_kwh``. ALTER is the only route,
    and a duplicate-column error is the expected answer when a half-applied
    upgrade is retried (issue #84); every other OperationalError propagates.
    """
    if from_version < 2:
        for statement in (
            "ALTER TABLE trips ADD COLUMN regen_kwh REAL",
            "ALTER TABLE trips ADD COLUMN origin TEXT NOT NULL DEFAULT 'live'",
            "ALTER TABLE charges ADD COLUMN origin TEXT NOT NULL DEFAULT 'live'",
        ):
            _add_column(conn, statement)
    if from_version < 3:
        for statement in (
            "ALTER TABLE trips ADD COLUMN pack_temp_min REAL",
            "ALTER TABLE trips ADD COLUMN pack_temp_max REAL",
            "ALTER TABLE trips ADD COLUMN pack_temp_mean REAL",
            "ALTER TABLE trips ADD COLUMN energy_coverage REAL",
            "ALTER TABLE trips ADD COLUMN max_long_accel REAL",
            "ALTER TABLE trips ADD COLUMN min_long_accel REAL",
            "ALTER TABLE trips ADD COLUMN max_lateral_accel REAL",
            "ALTER TABLE trips ADD COLUMN max_steer_angle REAL",
            "ALTER TABLE charges ADD COLUMN energy_input_kwh REAL",
            "ALTER TABLE charges ADD COLUMN pack_volt_start REAL",
            "ALTER TABLE charges ADD COLUMN pack_volt_end REAL",
            "ALTER TABLE charges ADD COLUMN pack_volt_min REAL",
            "ALTER TABLE charges ADD COLUMN pack_volt_max REAL",
            "ALTER TABLE charges ADD COLUMN pack_volt_mean REAL",
            "ALTER TABLE charges ADD COLUMN pack_temp_min REAL",
            "ALTER TABLE charges ADD COLUMN pack_temp_max REAL",
            "ALTER TABLE charges ADD COLUMN coverage REAL",
            "ALTER TABLE charges ADD COLUMN implied_pack_kwh REAL",
            "ALTER TABLE imports ADD COLUMN archive INTEGER NOT NULL DEFAULT 0",
        ):
            _add_column(conn, statement)
    if from_version < 4:
        _add_column(conn, "ALTER TABLE trips ADD COLUMN track_source TEXT")
    if from_version < 5:
        # Parked-drain causes. A store written before schema 5 keeps every row
        # it had; the new columns stay NULL, which the analysis reads as "not
        # reported" rather than "off".
        for statement in (
            "ALTER TABLE samples ADD COLUMN xguard INTEGER",
            "ALTER TABLE samples ADD COLUMN trunk_power INTEGER",
            "ALTER TABLE samples ADD COLUMN hvac INTEGER",
            "ALTER TABLE samples ADD COLUMN hvac_kind TEXT",
            "ALTER TABLE samples ADD COLUMN keep_warm INTEGER",
        ):
            _add_column(conn, statement)
    if from_version < 7:
        # The car's last-charge statistics. Schema 6 predates them; a database
        # that reached 6 without this deploy still needs the columns.
        for statement in (
            "ALTER TABLE samples ADD COLUMN charge_usage_kwh REAL",
            "ALTER TABLE samples ADD COLUMN charge_added_range_km REAL",
            "ALTER TABLE samples ADD COLUMN charge_time_ms REAL",
        ):
            _add_column(conn, statement)


@contextmanager
def opened(path: str, *, init: bool = True) -> Iterator[sqlite3.Connection]:
    """Writer/initialization connection that commits on a clean exit."""
    conn = connect(path)
    try:
        if init:
            init_db(conn)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def opened_read(path: str) -> Iterator[sqlite3.Connection]:
    """Read-only connection: never creates the file and never writes metadata.

    Issue #85: status/analytics reads must not need the writer lock (which an
    active writer's RESERVED lock blocks, even though a plain WAL SELECT would
    succeed). A missing store raises :class:`StoreUnavailableError` instead of
    silently looking like an empty history.
    """
    conn = connect(path, readonly=True)
    try:
        yield conn
    finally:
        conn.close()


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    return _get_meta(conn, key)


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    _set_meta(conn, key, value)


def upsert_vehicle(
    conn: sqlite3.Connection,
    vin: str,
    *,
    name: str | None = None,
    model: str | None = None,
    capacity_kwh: float | None = None,
    updated_at: int = 0,
) -> None:
    """Record the car's identity. Absent fields keep what is already stored."""
    conn.execute(
        """
        INSERT INTO vehicles(vin, name, model, capacity_kwh, updated_at)
        VALUES(?, ?, ?, ?, ?)
        ON CONFLICT(vin) DO UPDATE SET
            name = COALESCE(excluded.name, vehicles.name),
            model = COALESCE(excluded.model, vehicles.model),
            capacity_kwh = COALESCE(excluded.capacity_kwh, vehicles.capacity_kwh),
            updated_at = MAX(vehicles.updated_at, excluded.updated_at)
        """,
        (vin, name, model, capacity_kwh, updated_at),
    )


def get_vehicle(conn: sqlite3.Connection, vin: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM vehicles WHERE vin = ?", (vin,)).fetchone()
    return None if row is None else dict(row)


def insert_samples(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> int:
    """Insert telemetry rows, ignoring a timestamp already held.

    A duplicate is the normal case - the REST fallback and an MQTT frame can
    describe the same instant - and the first row wins. Returns how many rows
    were new, which is what the recorder reports as its write rate.
    """
    values = [tuple(row.get(column) for column in SAMPLE_COLUMNS) for row in rows]
    if not values:
        return 0
    before = conn.total_changes
    conn.executemany(
        f"INSERT OR IGNORE INTO samples({', '.join(SAMPLE_COLUMNS)}) "
        f"VALUES({', '.join('?' for _ in SAMPLE_COLUMNS)})",
        values,
    )
    return conn.total_changes - before


def samples_between(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM samples WHERE vin = ? AND ts >= ? AND ts < ? ORDER BY ts",
        (vin, start, end),
    ).fetchall()
    return [dict(row) for row in rows]


def last_sample(conn: sqlite3.Connection, vin: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM samples WHERE vin = ? ORDER BY ts DESC LIMIT 1", (vin,)
    ).fetchone()
    return None if row is None else dict(row)


def sample_count(conn: sqlite3.Connection, vin: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM samples WHERE vin = ?", (vin,)
    ).fetchone()
    return int(row["n"]) if row else 0


def oldest_sample(conn: sqlite3.Connection, vin: str) -> int | None:
    row = conn.execute(
        "SELECT MIN(ts) AS ts FROM samples WHERE vin = ?", (vin,)
    ).fetchone()
    return None if row is None or row["ts"] is None else int(row["ts"])


def newest_sample(conn: sqlite3.Connection, vin: str) -> int | None:
    row = conn.execute(
        "SELECT MAX(ts) AS ts FROM samples WHERE vin = ?", (vin,)
    ).fetchone()
    return None if row is None or row["ts"] is None else int(row["ts"])


def signals_since(conn: sqlite3.Connection, vin: str) -> int | None:
    """First sample that carries a parked-drain cause signal.

    The columns arrived in schema 5, so a store can hold months of drain data
    with no cause data at all. The page says so instead of implying the causes
    were off for all of it.
    """
    row = conn.execute(
        "SELECT MIN(ts) AS ts FROM samples WHERE vin = ? AND ("
        "xguard IS NOT NULL OR trunk_power IS NOT NULL OR hvac IS NOT NULL "
        "OR keep_warm IS NOT NULL)",
        (vin,),
    ).fetchone()
    return None if row is None or row["ts"] is None else int(row["ts"])


def delete_samples_before(conn: sqlite3.Connection, vin: str, cutoff: int) -> int:
    before = conn.total_changes
    conn.execute("DELETE FROM samples WHERE vin = ? AND ts < ?", (vin, cutoff))
    return conn.total_changes - before


#: Wake rows, in insert order. Kept beside SAMPLE_COLUMNS so the two readers
#: of a frame stay consistent.
WAKE_COLUMNS: tuple[str, ...] = (
    "vin", "ts", "kind", "bytes", "soc", "mode", "source", "query_kind", "gap_s",
)


def insert_wakes(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> int:
    """Insert wake rows, ignoring a timestamp already held."""
    values = [tuple(row.get(column) for column in WAKE_COLUMNS) for row in rows]
    if not values:
        return 0
    before = conn.total_changes
    conn.executemany(
        f"INSERT OR IGNORE INTO wakes({', '.join(WAKE_COLUMNS)}) "
        f"VALUES({', '.join('?' for _ in WAKE_COLUMNS)})",
        values,
    )
    return conn.total_changes - before


def wakes_between(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM wakes WHERE vin = ? AND ts >= ? AND ts < ? ORDER BY ts",
        (vin, start, end),
    ).fetchall()
    return [dict(row) for row in rows]


def wake_count(conn: sqlite3.Connection, vin: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM wakes WHERE vin = ?", (vin,)
    ).fetchone()
    return int(row["n"]) if row else 0


def wake_tracking_since(conn: sqlite3.Connection, vin: str) -> int | None:
    """When wake recording started for this store.

    The install time, not the first wake: the first wake can arrive days later,
    and using it would claim the hours before it were watched and found quiet.
    """
    raw = get_meta(conn, "wakes_since")
    try:
        if raw:
            return int(raw)
    except ValueError:
        pass
    return oldest_wake(conn, vin)


def last_wake(conn: sqlite3.Connection, vin: str) -> int | None:
    row = conn.execute(
        "SELECT MAX(ts) AS ts FROM wakes WHERE vin = ?", (vin,)
    ).fetchone()
    return None if row is None or row["ts"] is None else int(row["ts"])


def oldest_wake(conn: sqlite3.Connection, vin: str) -> int | None:
    row = conn.execute(
        "SELECT MIN(ts) AS ts FROM wakes WHERE vin = ?", (vin,)
    ).fetchone()
    return None if row is None or row["ts"] is None else int(row["ts"])


def delete_wakes_before(conn: sqlite3.Connection, vin: str, cutoff: int) -> int:
    before = conn.total_changes
    conn.execute("DELETE FROM wakes WHERE vin = ? AND ts < ?", (vin, cutoff))
    return conn.total_changes - before


def rebuild_start(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> int:
    """The earliest start a live rebuild must cover (issue #54).

    ``replace_trips`` and ``replace_charges`` delete only rows whose *start*
    falls inside the window they are given. A row that began before the window
    but still overlaps it would be re-derived from a truncated sample set while
    the original row stayed: every rebuild added another overlapping copy
    (~45 trips for one 15 Dec drive, measured 2026-12-18). So a rebuild starts
    at the earliest existing live row that overlaps the window.

    A store already damaged this way has overlapping live rows that no longer
    overlap a 3-day window; an overlapping pair is therefore also pulled into
    the rebuild, so one pass replaces the whole cluster with the trip the
    samples actually describe.
    """
    earliest = int(start)
    for table in ("trips", "charges"):
        row = conn.execute(
            f"SELECT MIN(started_at) AS started FROM {table} "
            "WHERE vin = ? AND origin = 'live' "
            "AND started_at < ? AND ended_at > ?",
            (vin, end, start),
        ).fetchone()
        if row is not None and row["started"] is not None:
            earliest = min(earliest, int(row["started"]))
        row = conn.execute(
            f"SELECT MIN(a.started_at) AS started FROM {table} a "
            f"JOIN {table} b ON a.vin = b.vin AND a.id != b.id "
            "WHERE a.vin = ? AND a.origin = 'live' AND b.origin = 'live' "
            "AND a.started_at < b.ended_at AND b.started_at < a.ended_at",
            (vin,),
        ).fetchone()
        if row is not None and row["started"] is not None:
            earliest = min(earliest, int(row["started"]))
    return earliest


def replace_trips(
    conn: sqlite3.Connection,
    vin: str,
    start: int,
    end: int,
    trips: Sequence[dict[str, Any]],
    points: dict[str, Sequence[dict[str, Any]]] | None = None,
) -> int:
    """Replace derived trips whose *start* falls in ``[start, end)``.

    Deleting by start rather than by overlap is deliberate: a rebuild window is
    chosen with a margin (the recorder rewrites the last few days), so any trip
    starting inside it is fully described by the new result.
    """
    points = points or {}
    ids = [trip["id"] for trip in trips]
    # Issue #78: children of the old live parents must go with them, or an
    # empty/changed rebuild leaves orphan trip_points behind. Select first, in
    # the same transaction that deletes the parents.
    old_ids = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM trips WHERE vin = ? AND started_at >= ? "
            "AND started_at < ? AND origin = 'live'",
            (vin, start, end),
        ).fetchall()
    ]
    # Only rows this pipeline produced. A backfilled export trip in the same
    # window is a different source and must survive a live rebuild.
    conn.execute(
        "DELETE FROM trips WHERE vin = ? AND started_at >= ? AND started_at < ? "
        "AND origin = 'live'",
        (vin, start, end),
    )
    child_ids = list(dict.fromkeys([*old_ids, *ids]))
    if child_ids:
        conn.executemany(
            "DELETE FROM trip_points WHERE trip_id = ?",
            [(trip_id,) for trip_id in child_ids],
        )
    conn.executemany(
        """
        INSERT INTO trips(id, vin, started_at, ended_at, distance_km, duration_s,
                          moving_s, energy_kwh, soc_start, soc_end, odometer_start,
                          odometer_end, max_speed_kmh, avg_speed_kmh, start_lat,
                          start_lon, end_lat, end_lon, points, regen_kwh,
                          track_source, origin)
        VALUES(:id, :vin, :started_at, :ended_at, :distance_km, :duration_s,
               :moving_s, :energy_kwh, :soc_start, :soc_end, :odometer_start,
               :odometer_end, :max_speed_kmh, :avg_speed_kmh, :start_lat,
               :start_lon, :end_lat, :end_lon, :points, NULL, 'live', 'live')
        """,
        trips,
    )
    for trip_id, rows in points.items():
        conn.executemany(
            "INSERT OR IGNORE INTO trip_points(trip_id, ts, lat, lon, speed_kmh, soc) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            [
                (trip_id, r.get("ts"), r.get("lat"), r.get("lon"),
                 r.get("speed_kmh"), r.get("soc"))
                for r in rows
            ],
        )
    return len(trips)


def replace_charges(
    conn: sqlite3.Connection,
    vin: str,
    start: int,
    end: int,
    charges: Sequence[dict[str, Any]],
    points: dict[str, Sequence[dict[str, Any]]] | None = None,
) -> int:
    points = points or {}
    ids = [charge["id"] for charge in charges]
    # Issue #58: the owner's total for a charge lives in its ``cost`` column and
    # must survive the live re-derivation, which deletes and re-inserts the rows.
    # Carry it across by charge id before the old rows go (a saved 0 is a real
    # value and is kept; None means "price it with the rate").
    saved = {
        row["id"]: (row["cost"], row["currency"])
        for row in conn.execute(
            "SELECT id, cost, currency FROM charges WHERE vin = ? AND origin = 'live' "
            "AND cost IS NOT NULL AND started_at >= ? AND started_at < ?",
            (vin, start, end),
        ).fetchall()
    }
    for charge in charges:
        if charge.get("cost") is None and charge["id"] in saved:
            charge["cost"], charge["currency"] = saved[charge["id"]]
    # Issue #78: children of the old live parents (not only the new ids).
    old_ids = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM charges WHERE vin = ? AND started_at >= ? "
            "AND started_at < ? AND origin = 'live'",
            (vin, start, end),
        ).fetchall()
    ]
    conn.execute(
        "DELETE FROM charges WHERE vin = ? AND started_at >= ? AND started_at < ? "
        "AND origin = 'live'",
        (vin, start, end),
    )
    child_ids = list(dict.fromkeys([*old_ids, *ids]))
    if child_ids:
        conn.executemany(
            "DELETE FROM charge_points WHERE charge_id = ?",
            [(charge_id,) for charge_id in child_ids],
        )
    rows = [
        {**charge, "coverage": charge.get("coverage")} for charge in charges
    ]
    conn.executemany(
        """
        INSERT INTO charges(id, vin, started_at, ended_at, energy_kwh, soc_start,
                            soc_end, range_start_km, range_end_km, peak_power_kw,
                            avg_power_kw, duration_s, is_dc, odometer_km, cost,
                            currency, start_lat, start_lon, estimated, coverage,
                            origin)
        VALUES(:id, :vin, :started_at, :ended_at, :energy_kwh, :soc_start,
               :soc_end, :range_start_km, :range_end_km, :peak_power_kw,
               :avg_power_kw, :duration_s, :is_dc, :odometer_km, :cost,
               :currency, :start_lat, :start_lon, :estimated, :coverage, 'live')
        """,
        rows,
    )
    for charge_id, rows in points.items():
        conn.executemany(
            "INSERT OR IGNORE INTO charge_points(charge_id, ts, power_kw, soc) "
            "VALUES(?, ?, ?, ?)",
            [
                (charge_id, r.get("ts"), r.get("power_kw"), r.get("soc"))
                for r in rows
            ],
        )
    return len(charges)


def delete_export_trips(
    conn: sqlite3.Connection, vin: str, ids: Sequence[str]
) -> int:
    """Delete export trips by id, and their tracks (issue #72)."""
    if not ids:
        return 0
    conn.executemany(
        "DELETE FROM trip_points WHERE trip_id = ?", [(trip_id,) for trip_id in ids]
    )
    before = conn.total_changes
    conn.executemany(
        "DELETE FROM trips WHERE id = ? AND vin = ? AND origin = 'export'",
        [(trip_id, vin) for trip_id in ids],
    )
    return conn.total_changes - before


def delete_export_charges(
    conn: sqlite3.Connection, vin: str, ids: Sequence[str]
) -> int:
    """Delete export charges by id, and their curves (issues #70 and #72)."""
    if not ids:
        return 0
    conn.executemany(
        "DELETE FROM charge_points WHERE charge_id = ?",
        [(charge_id,) for charge_id in ids],
    )
    before = conn.total_changes
    conn.executemany(
        "DELETE FROM charges WHERE id = ? AND vin = ? AND origin = 'export'",
        [(charge_id, vin) for charge_id in ids],
    )
    return conn.total_changes - before


def upsert_export_trips(conn: sqlite3.Connection, rows: Sequence[dict[str, Any]]) -> int:
    """Insert backfilled trips, replacing the same export row on a re-import.

    These are a different source from the live segmentation, so they carry
    ``origin = 'export'`` and are never deleted by a live rebuild. The id is
    derived from the trip's own start instant, which makes re-importing an
    overlapping rolling window idempotent.
    """
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT OR REPLACE INTO trips(id, vin, started_at, ended_at, distance_km,
                          duration_s, moving_s, energy_kwh, soc_start, soc_end,
                          odometer_start, odometer_end, max_speed_kmh, avg_speed_kmh,
                          start_lat, start_lon, end_lat, end_lon, points,
                          regen_kwh, pack_temp_min, pack_temp_max, pack_temp_mean,
                          energy_coverage, max_long_accel, min_long_accel,
                          max_lateral_accel, max_steer_angle, origin)
        VALUES(:id, :vin, :started_at, :ended_at, :distance_km, :duration_s,
               :moving_s, :energy_kwh, :soc_start, :soc_end, :odometer_start,
               :odometer_end, :max_speed_kmh, :avg_speed_kmh, :start_lat,
               :start_lon, :end_lat, :end_lon, :points, :regen_kwh,
               :pack_temp_min, :pack_temp_max, :pack_temp_mean,
               :energy_coverage, :max_long_accel, :min_long_accel,
               :max_lateral_accel, :max_steer_angle, 'export')
        """,
        rows,
    )
    return len(rows)


def charge_superseded_by_export(
    live: Mapping[str, Any], exports: Iterable[Mapping[str, Any]]
) -> bool:
    """True when a measured export charge covers a live charge's session.

    The live recorder derives a charge from the app's state of charge, which can
    lag or be recalibrated mid-session (a Tesla receipt can disagree with it by
    a large factor). An XPENG export has the 1 Hz pack energy and charger input,
    so for the same session it is the better row. A partial export - a charge
    that straddles the export's cutoff - does not cover the live session.
    """
    live_start, live_end = int(live["started_at"]), int(live["ended_at"])
    live_duration = live_end - live_start
    if live_duration <= 0:
        return False
    for export in exports:
        overlap = min(live_end, int(export["ended_at"])) - max(
            live_start, int(export["started_at"])
        )
        if overlap >= 0.9 * live_duration:
            return True
    return False


def export_charges_overlapping(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM charges WHERE vin = ? AND origin = 'export' "
        "AND started_at < ? AND ended_at > ?",
        (vin, end, start),
    ).fetchall()
    return [dict(row) for row in rows]


def supersede_live_charges(
    conn: sqlite3.Connection, vin: str, export_rows: Sequence[Mapping[str, Any]]
) -> tuple[int, int]:
    """Drop live charges a just-imported export covers; keep manual prices.

    Issue #70: a manual total on the live row (a saved zero included) moves to
    the one export row that replaces it. If the match is ambiguous (more than
    one export row) or the export row already carries a different manual price,
    the live row is kept and counted as a conflict: a manual entry is never
    silently overwritten. Returns ``(deleted, conflicts)``.
    """
    if not export_rows:
        return 0, 0
    start = min(int(row["started_at"]) for row in export_rows)
    end = max(int(row["ended_at"]) for row in export_rows)
    rows = conn.execute(
        "SELECT * FROM charges WHERE vin = ? AND origin = 'live' "
        "AND started_at < ? AND ended_at > ?",
        (vin, end, start),
    ).fetchall()
    deleted: list[str] = []
    conflicts = 0
    for row in rows:
        live = dict(row)
        matches = [
            export for export in export_rows
            if charge_superseded_by_export(live, [export])
        ]
        if not matches:
            continue
        if live.get("cost") is not None:
            manual = {
                (export.get("cost"), export.get("currency"))
                for export in matches
                if export.get("cost") is not None
            }
            if len(matches) != 1 or len(manual) > 1 or (
                manual
                and next(iter(manual)) != (live["cost"], live["currency"])
            ):
                conflicts += 1
                continue
            match = matches[0]
            match["cost"], match["currency"] = live["cost"], live["currency"]
            conn.execute(
                "UPDATE charges SET cost = ?, currency = ? WHERE id = ?",
                (live["cost"], live["currency"], match["id"]),
            )
        deleted.append(live["id"])
    if deleted:
        conn.executemany(
            "DELETE FROM charges WHERE id = ?", [(charge_id,) for charge_id in deleted]
        )
        conn.executemany(
            "DELETE FROM charge_points WHERE charge_id = ?",
            [(charge_id,) for charge_id in deleted],
        )
    return len(deleted), conflicts


def delete_superseded_live_charges(
    conn: sqlite3.Connection, vin: str, export_rows: Sequence[Mapping[str, Any]]
) -> int:
    """Deleted count only, for callers that do not need the conflict count."""
    return supersede_live_charges(conn, vin, export_rows)[0]


def upsert_export_charges(
    conn: sqlite3.Connection,
    rows: Sequence[dict[str, Any]],
    points: dict[str, Sequence[dict[str, Any]]] | None = None,
) -> int:
    """Insert backfilled charges and their taper curves."""
    points = points or {}
    if rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO charges(id, vin, started_at, ended_at,
                              energy_kwh, soc_start, soc_end, range_start_km,
                              range_end_km, peak_power_kw, avg_power_kw,
                              duration_s, is_dc, odometer_km, cost, currency,
                              start_lat, start_lon, estimated, energy_input_kwh,
                              pack_volt_start, pack_volt_end, pack_volt_min,
                              pack_volt_max, pack_volt_mean, pack_temp_min,
                              pack_temp_max, coverage, implied_pack_kwh, origin)
            VALUES(:id, :vin, :started_at, :ended_at, :energy_kwh, :soc_start,
                   :soc_end, :range_start_km, :range_end_km, :peak_power_kw,
                   :avg_power_kw, :duration_s, :is_dc, :odometer_km, :cost,
                   :currency, :start_lat, :start_lon, :estimated,
                   :energy_input_kwh, :pack_volt_start, :pack_volt_end,
                   :pack_volt_min, :pack_volt_max, :pack_volt_mean,
                   :pack_temp_min, :pack_temp_max, :coverage,
                   :implied_pack_kwh, 'export')
            """,
            rows,
        )
    for charge_id, curve in points.items():
        conn.execute("DELETE FROM charge_points WHERE charge_id = ?", (charge_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO charge_points(charge_id, ts, power_kw, soc) "
            "VALUES(?, ?, ?, ?)",
            [
                (charge_id, point.get("ts"), point.get("power_kw"), point.get("soc"))
                for point in curve
            ],
        )
    return len(rows)


def record_import(
    conn: sqlite3.Connection,
    *,
    filename: str,
    imported_at: int,
    trips: int,
    charges: int,
    skipped: int,
    archive: int = 0,
    seconds: float,
    error: str | None = None,
    digest: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO imports(filename, imported_at, trips, charges, skipped, "
        "archive, seconds, error, digest) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (filename, imported_at, trips, charges, skipped, archive,
         round(seconds, 2), error, digest),
    )


def imports_recent(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM imports ORDER BY imported_at DESC LIMIT ?", (int(limit),)
    ).fetchall()
    return [dict(row) for row in rows]


def imports_total(conn: sqlite3.Connection) -> int:
    """Every import run ever recorded, so a capped list can say what it left out."""
    row = conn.execute("SELECT COUNT(*) AS n FROM imports").fetchone()
    return int(row["n"]) if row else 0


def imported_trip_count(conn: sqlite3.Connection, vin: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM trips WHERE vin = ? AND origin = 'export'", (vin,)
    ).fetchone()
    return int(row["n"]) if row else 0


def imported_charge_count(conn: sqlite3.Connection, vin: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM charges WHERE vin = ? AND origin = 'export'", (vin,)
    ).fetchone()
    return int(row["n"]) if row else 0


def insert_export_samples(
    conn: sqlite3.Connection, rows: Sequence[tuple[str, int, str, str]]
) -> int:
    """Insert `(vin, ts, dataset, json)` archive rows, ignoring duplicates."""
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO export_samples(vin, ts, dataset, data) VALUES(?, ?, ?, ?)",
        rows,
    )
    return conn.total_changes - before


def export_sample_count(conn: sqlite3.Connection, vin: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM export_samples WHERE vin = ?", (vin,)
    ).fetchone()
    return int(row["n"]) if row else 0


def delete_export_samples_before(conn: sqlite3.Connection, vin: str, cutoff: int) -> int:
    before = conn.total_changes
    conn.execute(
        "DELETE FROM export_samples WHERE vin = ? AND ts < ?", (vin, cutoff)
    )
    return conn.total_changes - before


def imported_through(conn: sqlite3.Connection, vin: str) -> int | None:
    """The newest instant any backfilled row describes.

    Used to skip an export that is wholly older than what is already imported:
    these archives are rolling windows, so importing every daily download would
    re-parse the same month dozens of times for a handful of new days.
    """
    row = conn.execute(
        "SELECT MAX(ts) AS ts FROM ("
        "  SELECT MAX(ended_at) AS ts FROM trips WHERE vin = ? AND origin = 'export'"
        "  UNION ALL SELECT MAX(ended_at) FROM charges WHERE vin = ? AND origin = 'export'"
        "  UNION ALL SELECT MAX(ts) FROM export_samples WHERE vin = ?"
        ")",
        (vin, vin, vin),
    ).fetchone()
    return None if row is None or row["ts"] is None else int(row["ts"])


def archive_day_count(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> int:
    """Distinct UTC days with archive rows in a window.

    Coverage is a property of a window, not of the newest date: after importing
    a December export and an October one, November is still a gap even though
    ``MAX(ts)`` is December.
    """
    row = conn.execute(
        "SELECT COUNT(DISTINCT ts / 86400) AS n FROM export_samples "
        "WHERE vin = ? AND ts >= ? AND ts <= ?",
        (vin, int(start), int(end)),
    ).fetchone()
    return int(row["n"]) if row else 0


def import_seen(conn: sqlite3.Connection, digest: str) -> bool:
    """Whether this exact file was imported successfully before."""
    row = conn.execute(
        "SELECT 1 FROM imports WHERE digest = ? AND error IS NULL LIMIT 1", (digest,)
    ).fetchone()
    return row is not None


def export_trips_without_track(
    conn: sqlite3.Connection, vin: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM trips WHERE vin = ? AND origin = 'export' AND points = 0 "
        "ORDER BY started_at",
        (vin,),
    ).fetchall()
    return [dict(row) for row in rows]


def update_trip_track(
    conn: sqlite3.Connection,
    trip_id: str,
    points: Sequence[dict[str, Any]],
    *,
    source: str,
) -> None:
    """Replace one trip's track and record where it came from."""
    conn.execute("DELETE FROM trip_points WHERE trip_id = ?", (trip_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO trip_points(trip_id, ts, lat, lon, speed_kmh, soc) "
        "VALUES(?, ?, ?, ?, NULL, NULL)",
        [
            (trip_id, point.get("ts"), point.get("lat"), point.get("lon"))
            for point in points
        ],
    )
    conn.execute(
        "UPDATE trips SET points = ?, track_source = ? WHERE id = ?",
        (len(points), source, trip_id),
    )


def gps_track_count(conn: sqlite3.Connection, vin: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM trips WHERE vin = ? AND track_source = 'gpslogger'",
        (vin,),
    ).fetchone()
    return int(row["n"]) if row else 0


def latest_export_sample(
    conn: sqlite3.Connection, vin: str, dataset: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT ts, data FROM export_samples WHERE vin = ? AND dataset = ? "
        "ORDER BY ts DESC LIMIT 1",
        (vin, dataset),
    ).fetchone()
    return None if row is None else dict(row)


def replace_daily(
    conn: sqlite3.Connection,
    vin: str,
    first_day: str,
    last_day: str,
    rows: Sequence[dict[str, Any]],
) -> int:
    conn.execute(
        "DELETE FROM daily WHERE vin = ? AND day >= ? AND day <= ?",
        (vin, first_day, last_day),
    )
    conn.executemany(
        """
        INSERT INTO daily(vin, day, distance_km, energy_kwh, charge_kwh, trips, charges)
        VALUES(:vin, :day, :distance_km, :energy_kwh, :charge_kwh, :trips, :charges)
        """,
        rows,
    )
    return len(rows)


def trips_between(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM trips WHERE vin = ? AND started_at >= ? AND started_at < ? "
        "ORDER BY started_at DESC",
        (vin, start, end),
    ).fetchall()
    return [dict(row) for row in rows]


def trip(conn: sqlite3.Connection, vin: str, trip_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM trips WHERE vin = ? AND id = ?", (vin, trip_id)
    ).fetchone()
    return None if row is None else dict(row)


def trip_points(conn: sqlite3.Connection, trip_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT ts, lat, lon, speed_kmh, soc FROM trip_points "
        "WHERE trip_id = ? ORDER BY ts",
        (trip_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def charges_between(
    conn: sqlite3.Connection, vin: str, start: int, end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM charges WHERE vin = ? AND started_at >= ? AND started_at < ? "
        "ORDER BY started_at DESC",
        (vin, start, end),
    ).fetchall()
    return [dict(row) for row in rows]


def charge(conn: sqlite3.Connection, vin: str, charge_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM charges WHERE vin = ? AND id = ?", (vin, charge_id)
    ).fetchone()
    return None if row is None else dict(row)


def set_charge_cost(
    conn: sqlite3.Connection,
    vin: str,
    charge_id: str,
    cost: float | None,
    currency: str | None = None,
) -> bool:
    """Set (or clear) what one charge actually cost; True when the row exists.

    Issue #58: public and free chargers do not match the flat household rate.
    ``None`` clears the saved total, back to energy x the configured rate. The
    live rebuild preserves the value by charge id (``replace_charges``).
    """
    if cost is None:
        cursor = conn.execute(
            "UPDATE charges SET cost = NULL, currency = NULL WHERE vin = ? AND id = ?",
            (vin, charge_id),
        )
    else:
        cursor = conn.execute(
            "UPDATE charges SET cost = ?, currency = ? WHERE vin = ? AND id = ?",
            (float(cost), currency, vin, charge_id),
        )
    return cursor.rowcount > 0


def charge_points(conn: sqlite3.Connection, charge_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT ts, power_kw, soc FROM charge_points WHERE charge_id = ? ORDER BY ts",
        (charge_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def daily_between(
    conn: sqlite3.Connection, vin: str, first_day: str, last_day: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM daily WHERE vin = ? AND day >= ? AND day <= ? ORDER BY day",
        (vin, first_day, last_day),
    ).fetchall()
    return [dict(row) for row in rows]


def totals(conn: sqlite3.Connection, vin: str) -> dict[str, Any]:
    """Lifetime figures two cheap queries can answer."""
    trip = conn.execute(
        "SELECT COUNT(*) AS trips, COALESCE(SUM(distance_km), 0) AS distance_km, "
        "COALESCE(SUM(energy_kwh), 0) AS energy_kwh, "
        "COALESCE(SUM(moving_s), 0) AS moving_s, MIN(started_at) AS first_trip "
        "FROM trips WHERE vin = ?",
        (vin,),
    ).fetchone()
    charge = conn.execute(
        "SELECT COUNT(*) AS charges, COALESCE(SUM(energy_kwh), 0) AS energy_kwh, "
        "COALESCE(SUM(cost), 0) AS cost, MAX(peak_power_kw) AS peak_power_kw "
        "FROM charges WHERE vin = ?",
        (vin,),
    ).fetchone()
    return {
        "trips": int(trip["trips"]),
        "distance_km": float(trip["distance_km"]),
        "trip_energy_kwh": float(trip["energy_kwh"]),
        "moving_s": int(trip["moving_s"]),
        "first_trip": trip["first_trip"],
        "charges": int(charge["charges"]),
        "charge_energy_kwh": float(charge["energy_kwh"]),
        "cost": float(charge["cost"]),
        "peak_power_kw": charge["peak_power_kw"],
    }
