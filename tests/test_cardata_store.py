#!/usr/bin/env python3
"""The local datastore's schema and idempotent writes.

    python3 tests/test_cardata_store.py
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


store = _load("xpengtest.cardata_store", PKG / "cardata_store.py")

VIN = "L1NNSGHA0SB000000"


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = f"{self.tmp.name}/cardata.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_creates_every_table(self):
        with store.opened(self.path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        for table in ("samples", "trips", "trip_points", "charges", "charge_points", "daily", "vehicles", "meta"):
            self.assertIn(table, names)

    def test_samples_are_deduplicated_on_vin_and_timestamp(self):
        row = {"vin": VIN, "ts": 1000, "soc": 50, "odometer_km": 100.0, "source": "mqtt"}
        with store.opened(self.path) as conn:
            self.assertEqual(store.insert_samples(conn, [row]), 1)
            self.assertEqual(store.insert_samples(conn, [dict(row, soc=51)]), 0)
            held = store.samples_between(conn, VIN, 0, 2000)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["soc"], 50.0, "the first row for an instant wins")

    def test_samples_are_ordered_and_ranged(self):
        rows = [{"vin": VIN, "ts": ts, "soc": ts / 10, "source": "mqtt"} for ts in (300, 100, 200, 400)]
        with store.opened(self.path) as conn:
            store.insert_samples(conn, rows)
            held = store.samples_between(conn, VIN, 150, 350)
        self.assertEqual([row["ts"] for row in held], [200, 300])

    def test_replacing_trips_removes_the_old_window_only(self):
        def trip(ts: int) -> dict:
            return {
                "id": f"trip:{VIN}:{ts}", "vin": VIN, "started_at": ts, "ended_at": ts + 600,
                "distance_km": 5.0, "duration_s": 600, "moving_s": 500, "energy_kwh": 1.2,
                "soc_start": 80, "soc_end": 78, "odometer_start": 100, "odometer_end": 105,
                "max_speed_kmh": 60, "avg_speed_kmh": 36, "start_lat": None, "start_lon": None,
                "end_lat": None, "end_lon": None, "points": 0,
            }

        with store.opened(self.path) as conn:
            store.replace_trips(conn, VIN, 0, 10_000, [trip(1000), trip(5000)])
            store.replace_trips(conn, VIN, 0, 2000, [trip(1000)])
            held = store.trips_between(conn, VIN, 0, 10_000)
        self.assertEqual([row["started_at"] for row in held], [5000, 1000])

    def test_trip_points_are_stored_and_read_back(self):
        trip = {
            "id": f"trip:{VIN}:1000", "vin": VIN, "started_at": 1000, "ended_at": 1600,
            "distance_km": 3.0, "duration_s": 600, "moving_s": 500, "energy_kwh": 0.8,
            "soc_start": 70, "soc_end": 69, "odometer_start": 10, "odometer_end": 13,
            "max_speed_kmh": 50, "avg_speed_kmh": 30, "start_lat": -33.8, "start_lon": 151.2,
            "end_lat": -33.7, "end_lon": 151.1, "points": 2,
        }
        points = {trip["id"]: [
            {"ts": 1000, "lat": -33.8, "lon": 151.2, "speed_kmh": 0, "soc": 70},
            {"ts": 1060, "lat": -33.7, "lon": 151.1, "speed_kmh": 40, "soc": 69},
        ]}
        with store.opened(self.path) as conn:
            store.replace_trips(conn, VIN, 0, 2000, [trip], points)
            held = store.trip_points(conn, trip["id"])
        self.assertEqual(len(held), 2)
        self.assertAlmostEqual(held[1]["lat"], -33.7)

    def test_daily_replace_is_scoped_to_the_range(self):
        rows = [
            {"vin": VIN, "day": "2026-12-01", "distance_km": 10, "energy_kwh": 1, "charge_kwh": 0, "trips": 1, "charges": 0},
            {"vin": VIN, "day": "2026-12-02", "distance_km": 20, "energy_kwh": 2, "charge_kwh": 5, "trips": 2, "charges": 1},
        ]
        with store.opened(self.path) as conn:
            store.replace_daily(conn, VIN, "2026-12-01", "2026-12-02", rows)
            store.replace_daily(conn, VIN, "2026-12-01", "2026-12-01", [rows[0]])
            held = store.daily_between(conn, VIN, "2026-12-01", "2026-12-31")
        self.assertEqual([row["day"] for row in held], ["2026-12-01", "2026-12-02"])
        self.assertEqual(held[1]["distance_km"], 20.0)

    def test_totals_sum_only_this_vin(self):
        other = "L1NNSGHA0SB999999"
        def trip(vin: str, ts: int) -> dict:
            return {
                "id": f"trip:{vin}:{ts}", "vin": vin, "started_at": ts, "ended_at": ts + 60,
                "distance_km": 10.0, "duration_s": 60, "moving_s": 60, "energy_kwh": 2.0,
                "soc_start": 50, "soc_end": 48, "odometer_start": 0, "odometer_end": 10,
                "max_speed_kmh": 50, "avg_speed_kmh": 40, "start_lat": None, "start_lon": None,
                "end_lat": None, "end_lon": None, "points": 0,
            }
        with store.opened(self.path) as conn:
            store.replace_trips(conn, VIN, 0, 10_000, [trip(VIN, 1000)])
            store.replace_trips(conn, other, 0, 10_000, [trip(other, 2000), trip(other, 3000)])
            figures = store.totals(conn, VIN)
        self.assertEqual(figures["trips"], 1)
        self.assertEqual(figures["distance_km"], 10.0)

    def test_pruning_removes_old_samples_only(self):
        rows = [{"vin": VIN, "ts": ts, "soc": 50, "source": "mqtt"} for ts in (100, 500, 900)]
        with store.opened(self.path) as conn:
            store.insert_samples(conn, rows)
            removed = store.delete_samples_before(conn, VIN, 500)
            remaining = store.samples_between(conn, VIN, 0, 10_000)
        self.assertEqual(removed, 1)
        self.assertEqual([row["ts"] for row in remaining], [500, 900])

    def test_vehicle_keeps_fields_it_is_not_given(self):
        with store.opened(self.path) as conn:
            store.upsert_vehicle(conn, VIN, name="G6", capacity_kwh=87.5)
            store.upsert_vehicle(conn, VIN, model="G6 Performance")
            held = store.get_vehicle(conn, VIN)
        self.assertEqual(held["name"], "G6")
        self.assertEqual(held["model"], "G6 Performance")
        self.assertEqual(held["capacity_kwh"], 87.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
