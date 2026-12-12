#!/usr/bin/env python3
"""GPSLogger tracks for backfilled trips.

    python3 tests/test_cardata_gps.py

A Data Act export has no coordinates. These tests build a GPSLogger database
shaped like the one on the box (ISO timestamps, one row per device, accuracy per
fix) and pin the rules that make attaching safe: the car's device only, export
trips only, two fixes minimum, and no duplicate work on a re-run.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()
VIN = "L1NNSGHA3SB800783"
CAR = "device_tracker.xpg006_gpslogger"
PHONE = "device_tracker.oneplus15"


def _package() -> types.ModuleType:
    package = types.ModuleType("xpengtest")
    package.__path__ = []  # type: ignore[attr-defined]
    sys.modules["xpengtest"] = package
    for name in ("cardata_store", "cardata_derive", "cardata_analytics"):
        spec = importlib.util.spec_from_file_location(
            f"xpengtest.{name}", PKG / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"xpengtest.{name}"] = module
        spec.loader.exec_module(module)
        setattr(package, name, module)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_gps", PKG / "cardata_gps.py"
    )
    gps = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_gps"] = gps
    spec.loader.exec_module(gps)
    setattr(package, "cardata_gps", gps)
    return package


package = _package()
store = package.cardata_store
gps = package.cardata_gps

TRIP_START = int(datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc).timestamp())
TRIP_END = TRIP_START + 1200


def trip_row(started=TRIP_START, ended=TRIP_END) -> dict:
    return {
        "id": f"export:trip:{VIN}:{started}", "vin": VIN,
        "started_at": started, "ended_at": ended,
        "distance_km": 12.0, "duration_s": ended - started,
        "moving_s": ended - started, "energy_kwh": 2.1,
        "soc_start": 70, "soc_end": 67, "odometer_start": 100, "odometer_end": 112,
        "max_speed_kmh": 60, "avg_speed_kmh": 36,
        "start_lat": None, "start_lon": None, "end_lat": None, "end_lon": None,
        "points": 0, "regen_kwh": 0.3, "pack_temp_min": 24, "pack_temp_max": 28,
        "pack_temp_mean": 26, "energy_coverage": 1.0, "max_long_accel": 1.2,
        "min_long_accel": -1.4, "max_lateral_accel": 0.6, "max_steer_angle": 90,
    }


class GpsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = f"{self.tmp.name}/cardata.db"
        self.gps_path = f"{self.tmp.name}/gpslogger.db"
        conn = sqlite3.connect(self.gps_path)
        conn.execute(
            "CREATE TABLE points (id INTEGER PRIMARY KEY, device TEXT, name TEXT, "
            "ts TEXT, lat REAL, lon REAL, accuracy REAL, altitude REAL, speed REAL, "
            "course REAL, battery REAL, zone TEXT)"
        )
        rows = []
        for index in range(-2, 23):
            stamp = TRIP_START + index * 60
            rows.append((
                CAR, "XPG006_GPSLogger",
                datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                -33.86 - index * 0.001, 151.20 + index * 0.001,
                500.0 if index == 5 else 10.0,
            ))
            rows.append((
                PHONE, "OnePlus15",
                datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                -33.90, 151.30, 10.0,
            ))
        conn.executemany(
            "INSERT INTO points(device, name, ts, lat, lon, accuracy) VALUES(?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()
        with store.opened(self.store_path) as conn:
            store.upsert_export_trips(conn, [trip_row()])

    def tearDown(self):
        self.tmp.cleanup()

    def test_guess_device_prefers_the_car(self):
        entries = gps.devices(self.gps_path)
        self.assertEqual(gps.guess_device(entries), CAR)

    def test_attach_gives_a_trip_a_track_and_a_source(self):
        result = gps.attach_tracks(
            store_path=self.store_path, vin=VIN, gps_path=self.gps_path
        )
        self.assertEqual(result["attached"], 1)
        with store.opened(self.store_path) as conn:
            trip = store.export_trips_without_track(conn, VIN)
            rows = conn.execute(
                "SELECT points, track_source FROM trips WHERE id = ?",
                (trip_row()["id"],),
            ).fetchone()
            track = store.trip_points(conn, trip_row()["id"])
        self.assertEqual(trip, [])
        self.assertEqual(rows["track_source"], "gpslogger")
        self.assertGreaterEqual(rows["points"], 2)
        self.assertEqual(len(track), rows["points"])
        self.assertTrue(all(point["lat"] is not None for point in track))

    def test_the_bad_accuracy_fix_is_dropped(self):
        gps.attach_tracks(
            store_path=self.store_path, vin=VIN, gps_path=self.gps_path
        )
        with store.opened(self.store_path) as conn:
            track = store.trip_points(conn, trip_row()["id"])
        self.assertTrue(all(abs(point["lat"] + 33.86 + 0.005) > 1e-6 for point in track))

    def test_a_second_run_attaches_nothing(self):
        gps.attach_tracks(
            store_path=self.store_path, vin=VIN, gps_path=self.gps_path
        )
        second = gps.attach_tracks(
            store_path=self.store_path, vin=VIN, gps_path=self.gps_path
        )
        self.assertEqual(second["attached"], 0)

    def test_a_trip_outside_coverage_stays_without_a_map(self):
        with store.opened(self.store_path) as conn:
            store.upsert_export_trips(conn, [trip_row(TRIP_START + 86400, TRIP_END + 86400)])
        result = gps.attach_tracks(
            store_path=self.store_path, vin=VIN, gps_path=self.gps_path
        )
        self.assertEqual(result["attached"], 1)
        self.assertEqual(result["without"], 1)

    def test_live_trips_are_never_touched(self):
        live = dict(trip_row())
        live["id"] = f"trip:{VIN}:{TRIP_START}"
        with store.opened(self.store_path) as conn:
            store.replace_trips(conn, VIN, 0, 2**40, [live])
        gps.attach_tracks(
            store_path=self.store_path, vin=VIN, gps_path=self.gps_path
        )
        with store.opened(self.store_path) as conn:
            rows = conn.execute(
                "SELECT points, track_source FROM trips WHERE id = ?", (live["id"],)
            ).fetchone()
        self.assertEqual(rows["points"], 0)
        self.assertNotEqual(rows["track_source"], "gpslogger")


if __name__ == "__main__":
    unittest.main(verbosity=2)
