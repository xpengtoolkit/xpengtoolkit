"""Attach GPSLogger positions to trips that have no track of their own.

A Data Act export carries no coordinates. If the car also reports through
GPSLogger (the Android app or the integration's database at
``/config/gps/gpslogger.db``), those fixes are in a separate SQLite file keyed by
time — and a backfilled trip can borrow them.

Three rules keep this honest:

* **Only export trips are touched.** A live trip already has the car's own GPS;
  overwriting it with a phone-tracker fix would be a downgrade.
* **The device is chosen, not guessed silently.** GPSLogger stores a row per
  device, and the same database holds phones. The default picks a name
  containing XPENG/XPG/G6, and the option overrides it; no match means nothing
  is attached.
* **A track needs at least two fixes inside the trip.** One point is a dot, not
  a route; a trip outside the tracker's coverage is left without a map rather
  than given a straight line between unrelated positions.

The GPSLogger file is opened **read-only**: it belongs to whichever component
writes it, and this module only reads.
"""
from __future__ import annotations

import bisect
import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from . import cardata_store

_LOGGER = logging.getLogger(__name__)

#: Fixes worse than this are dropped. The car tracker measured 10-50 m; a
#: 200 m cell-tower fix would put the route in the next street.
MAX_ACCURACY_M = 150.0

#: A trip's window widened by this, for a tracker that samples once a minute.
TRIP_MARGIN_SECONDS = 120

#: Stored track resolution. The source samples about once a minute; keeping it
#: at a minute means a 20-minute drive is 20 rows, not thousands.
TRACK_INTERVAL_SECONDS = 60

#: Name fragments that identify the car's tracker, in preference order.
CAR_NAME_HINTS = ("xpeng", "xpg", "g6", "g9")


def _connect_ro(path: str) -> sqlite3.Connection:
    """Read-only connection to a database another component owns."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def available(path: str | None) -> bool:
    return bool(path) and os.path.isfile(path)


def devices(path: str) -> list[dict[str, Any]]:
    """Every tracker in the file, with its row count and time range."""
    if not available(path):
        return []
    try:
        with _connect_ro(path) as conn:
            rows = conn.execute(
                "SELECT device, name, COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last "
                "FROM points GROUP BY device, name ORDER BY n DESC"
            ).fetchall()
    except sqlite3.Error as err:
        _LOGGER.warning("GPSLogger database unreadable at %s: %s", path, err)
        return []
    return [dict(row) for row in rows]


def guess_device(entries: Iterable[dict[str, Any]]) -> str | None:
    """The car's tracker id, by name hint, or None when nothing matches."""
    entries = list(entries)
    for hint in CAR_NAME_HINTS:
        for entry in entries:
            text = f"{entry.get('name') or ''} {entry.get('device') or ''}".lower()
            if hint in text:
                return str(entry.get("device"))
    return None


def _epoch(value: object) -> int | None:
    """GPSLogger stores ISO-8601 strings; accept epoch numbers too."""
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp())


def load_points(
    path: str, device: str, start: int, end: int
) -> list[dict[str, Any]]:
    """Usable fixes for one device in a window, sorted by time."""
    if not available(path):
        return []
    try:
        with _connect_ro(path) as conn:
            rows = conn.execute(
                "SELECT ts, lat, lon, accuracy FROM points "
                "WHERE device = ? AND ts >= ? AND ts <= ?",
                (device, _iso(start), _iso(end)),
            ).fetchall()
    except sqlite3.Error as err:
        _LOGGER.warning("GPSLogger read failed at %s: %s", path, err)
        return []
    points: list[dict[str, Any]] = []
    for row in rows:
        ts = _epoch(row["ts"])
        if ts is None or row["lat"] is None or row["lon"] is None:
            continue
        accuracy = row["accuracy"]
        if accuracy is not None and float(accuracy) > MAX_ACCURACY_M:
            continue
        points.append({
            "ts": ts, "lat": float(row["lat"]), "lon": float(row["lon"]),
            "accuracy": None if accuracy is None else float(accuracy),
        })
    points.sort(key=lambda point: point["ts"])
    return points


def _iso(epoch: int) -> str:
    """The comparison bound in the form GPSLogger stores."""
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _within_trip(
    points: list[dict[str, Any]], started: int, ended: int
) -> list[dict[str, Any]]:
    """The fixes belonging to one trip, widened by a sampling margin once.

    The strict window is tried first. Only when it holds fewer than two fixes is
    the margin used, so a track is not extended into the next drive just because
    the tracker happened to sample a minute before the trip begins.
    """
    times = [point["ts"] for point in points]
    low = bisect.bisect_left(times, started)
    high = bisect.bisect_right(times, ended)
    selected = points[low:high]
    if len(selected) >= 2:
        return selected
    low = bisect.bisect_left(times, started - TRIP_MARGIN_SECONDS)
    high = bisect.bisect_right(times, ended + TRIP_MARGIN_SECONDS)
    return points[low:high]


def _downsample(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One fix a minute, preferring the most accurate in each bucket."""
    buckets: dict[int, dict[str, Any]] = {}
    for point in points:
        bucket = point["ts"] // TRACK_INTERVAL_SECONDS
        held = buckets.get(bucket)
        if held is None:
            buckets[bucket] = point
        else:
            held_accuracy = held.get("accuracy") or 999.0
            accuracy = point.get("accuracy") or 999.0
            if accuracy < held_accuracy:
                buckets[bucket] = point
    return [buckets[key] for key in sorted(buckets)]


def attach_tracks(
    *,
    store_path: str,
    vin: str,
    gps_path: str,
    device: str | None = None,
) -> dict[str, Any]:
    """Give every backfilled trip without a track the best GPSLogger route.

    Idempotent: only export trips with ``points = 0`` are considered, so running
    it after every import (or from the panel) cannot rebuild the same track.
    """
    result = {"attached": 0, "without": 0, "device": device, "available": available(gps_path)}
    if not available(gps_path):
        return result
    entries = devices(gps_path)
    if device is None:
        device = guess_device(entries)
        result["device"] = device
    if device is None:
        result["without"] = 1
        return result

    with cardata_store.opened(store_path) as conn:
        trips = cardata_store.export_trips_without_track(conn, vin)
        if not trips:
            return result
        first = min(int(trip["started_at"]) for trip in trips) - TRIP_MARGIN_SECONDS
        last = max(int(trip["ended_at"]) for trip in trips) + TRIP_MARGIN_SECONDS
        points = load_points(gps_path, device, first, last)
        if not points:
            result["without"] = len(trips)
            return result

        for trip in trips:
            selected = _within_trip(points, int(trip["started_at"]), int(trip["ended_at"]))
            track = _downsample(selected)
            if len(track) < 2:
                result["without"] += 1
                continue
            cardata_store.update_trip_track(
                conn,
                trip["id"],
                [
                    {"ts": point["ts"], "lat": point["lat"], "lon": point["lon"]}
                    for point in track
                ],
                source="gpslogger",
            )
            result["attached"] += 1
    return result
