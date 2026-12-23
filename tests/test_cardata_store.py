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
        for table in ("samples", "wakes", "trips", "trip_points", "charges", "charge_points", "daily", "vehicles", "meta"):
            self.assertIn(table, names)

    def test_samples_are_deduplicated_on_vin_and_timestamp(self):
        row = {"vin": VIN, "ts": 1000, "soc": 50, "odometer_km": 100.0, "source": "mqtt"}
        with store.opened(self.path) as conn:
            self.assertEqual(store.insert_samples(conn, [row]), 1)
            self.assertEqual(store.insert_samples(conn, [dict(row, soc=51)]), 0)
            held = store.samples_between(conn, VIN, 0, 2000)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["soc"], 50.0, "the first row for an instant wins")

    def test_wakes_round_trip_and_deduplicate(self):
        row = {
            "vin": VIN, "ts": 5000, "kind": "full", "bytes": 4909, "soc": 69.0,
            "mode": 1, "source": "integration", "query_kind": "force_upload",
            "gap_s": 8400,
        }
        with store.opened(self.path) as conn:
            self.assertEqual(store.insert_wakes(conn, [row]), 1)
            self.assertEqual(store.insert_wakes(conn, [dict(row, source="car")]), 0)
            held = store.wakes_between(conn, VIN, 0, 6000)
            self.assertEqual(store.wake_count(conn, VIN), 1)
            self.assertEqual(store.oldest_wake(conn, VIN), 5000)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["source"], "integration", "the first row wins")
        self.assertEqual(held[0]["gap_s"], 8400)

    def test_wake_tracking_since_stays_at_the_install_time_after_a_wake(self):
        with store.opened(self.path) as conn:
            since = store.wake_tracking_since(conn, VIN)
            self.assertIsNotNone(since, "a fresh store dates its wake recording")
            store.insert_wakes(conn, [{"vin": VIN, "ts": since + 100, "kind": "full"}])
            self.assertEqual(
                store.wake_tracking_since(conn, VIN), since,
                "the first wake must not move the start of the watched window",
            )

    def test_pruning_removes_old_wakes(self):
        with store.opened(self.path) as conn:
            store.insert_wakes(conn, [
                {"vin": VIN, "ts": 1000, "kind": "full"},
                {"vin": VIN, "ts": 9000, "kind": "full"},
            ])
            removed = store.delete_wakes_before(conn, VIN, 5000)
            self.assertEqual(removed, 1)
            self.assertEqual(store.wake_count(conn, VIN), 1)

    def test_samples_are_ordered_and_ranged(self):
        rows = [{"vin": VIN, "ts": ts, "soc": ts / 10, "source": "mqtt"} for ts in (300, 100, 200, 400)]
        with store.opened(self.path) as conn:
            store.insert_samples(conn, rows)
            held = store.samples_between(conn, VIN, 150, 350)
        self.assertEqual([row["ts"] for row in held], [200, 300])

    def test_cause_signals_round_trip_and_since_is_the_first(self):
        rows = [
            {"vin": VIN, "ts": 1000, "soc": 50, "source": "mqtt"},
            {"vin": VIN, "ts": 2000, "soc": 49, "xguard": 1, "trunk_power": 0,
             "hvac": 1, "hvac_kind": "cool", "keep_warm": None, "source": "mqtt"},
        ]
        with store.opened(self.path) as conn:
            store.insert_samples(conn, rows)
            held = store.samples_between(conn, VIN, 0, 3000)
            since = store.signals_since(conn, VIN)
        self.assertIsNone(held[0]["xguard"], "an older frame reported nothing")
        self.assertEqual(held[1]["xguard"], 1)
        self.assertEqual(held[1]["hvac_kind"], "cool")
        self.assertEqual(since, 2000)

    def test_signals_since_is_none_when_nothing_was_reported(self):
        with store.opened(self.path) as conn:
            store.insert_samples(conn, [{"vin": VIN, "ts": 1000, "soc": 50}])
            self.assertIsNone(store.signals_since(conn, VIN))

    def test_a_schema_4_store_is_migrated_with_the_signal_columns(self):
        conn = store.connect(self.path)
        conn.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE samples(
                vin TEXT NOT NULL, ts INTEGER NOT NULL, soc REAL, range_km REAL,
                odometer_km REAL, speed_kmh REAL, power_kw REAL, lat REAL, lon REAL,
                heading REAL, charging INTEGER, plugged INTEGER, shift TEXT,
                cabin_c REAL, outside_c REAL, tyre_fl REAL, tyre_fr REAL,
                tyre_rl REAL, tyre_rr REAL, source TEXT,
                PRIMARY KEY (vin, ts)
            ) WITHOUT ROWID;
            INSERT INTO meta VALUES ('schema_version', '4');
            INSERT INTO samples(vin, ts, soc) VALUES ('%s', 1000, 55);
            """
            % VIN
        )
        conn.commit()
        conn.close()
        with store.opened(self.path) as conn:
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(samples)")
            }
            kept = store.samples_between(conn, VIN, 0, 2000)
        for column in ("xguard", "trunk_power", "hvac", "hvac_kind", "keep_warm"):
            self.assertIn(column, columns)
        self.assertEqual(kept[0]["soc"], 55.0, "existing rows survive the migration")
        self.assertIsNone(kept[0]["xguard"], "the new columns start unknown")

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

    def test_import_history_can_report_what_the_cap_left_out(self):
        with store.opened(self.path) as conn:
            self.assertEqual(store.imports_total(conn), 0)
            for index in range(3):
                store.record_import(
                    conn, filename=f"2026-12-0{index + 1}-1400-abc.zip",
                    imported_at=1000 + index, trips=1, charges=0, skipped=0,
                    seconds=1.0,
                )
            self.assertEqual(store.imports_total(conn), 3)
            self.assertEqual(len(store.imports_recent(conn, 2)), 2)

    def test_vehicle_keeps_fields_it_is_not_given(self):

        with store.opened(self.path) as conn:
            store.upsert_vehicle(conn, VIN, name="G6", capacity_kwh=87.5)
            store.upsert_vehicle(conn, VIN, model="G6 Performance")
            held = store.get_vehicle(conn, VIN)
        self.assertEqual(held["name"], "G6")
        self.assertEqual(held["model"], "G6 Performance")
        self.assertEqual(held["capacity_kwh"], 87.5)


def _charge(charge_id="charge:L1NNSGHA0SB000000:2000", started=2000, **overrides):
    row = {
        "id": charge_id, "vin": VIN, "started_at": started, "ended_at": started + 3600,
        "energy_kwh": 20.0, "soc_start": 40, "soc_end": 70, "range_start_km": 200,
        "range_end_km": 350, "peak_power_kw": 7.0, "avg_power_kw": 6.5,
        "duration_s": 3600, "is_dc": 0, "odometer_km": 12000.0, "cost": None,
        "currency": None, "start_lat": None, "start_lon": None, "estimated": 0,
    }
    row.update(overrides)
    return row


class ChargeCostTest(unittest.TestCase):
    """Issue #58: what one charge actually cost, saved and kept across rebuilds."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = f"{self.tmp.name}/cardata.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _get(self, charge_id="charge:L1NNSGHA0SB000000:2000"):
        with store.opened(self.path) as conn:
            return store.charge(conn, VIN, charge_id)

    def test_setting_and_clearing_the_total(self):
        with store.opened(self.path) as conn:
            store.replace_charges(conn, VIN, 0, 2**40, [_charge()], {})
            self.assertTrue(
                store.set_charge_cost(conn, VIN, "charge:L1NNSGHA0SB000000:2000", 12.5, "EUR")
            )
            self.assertFalse(store.set_charge_cost(conn, VIN, "charge:nope", 1.0, "EUR"))
        row = self._get()
        self.assertEqual(row["cost"], 12.5)
        self.assertEqual(row["currency"], "EUR")
        with store.opened(self.path) as conn:
            self.assertTrue(
                store.set_charge_cost(conn, VIN, "charge:L1NNSGHA0SB000000:2000", None)
            )
        self.assertIsNone(self._get()["cost"])
        self.assertIsNone(self._get()["currency"])

    def test_a_rebuild_keeps_the_saved_total(self):
        with store.opened(self.path) as conn:
            store.replace_charges(conn, VIN, 0, 2**40, [_charge(cost=12.5, currency="EUR")], {})
            # The rebuild re-derives the charge with cost None, same id.
            store.replace_charges(conn, VIN, 0, 2**40, [_charge()], {})
        self.assertEqual(self._get()["cost"], 12.5)
        self.assertEqual(self._get()["currency"], "EUR")

    def test_a_free_charge_keeps_its_zero(self):
        with store.opened(self.path) as conn:
            store.replace_charges(conn, VIN, 0, 2**40, [_charge()], {})
            store.set_charge_cost(conn, VIN, "charge:L1NNSGHA0SB000000:2000", 0.0, "EUR")
            store.replace_charges(conn, VIN, 0, 2**40, [_charge()], {})
        self.assertEqual(self._get()["cost"], 0.0)

    def test_clearing_returns_the_charge_to_the_rate(self):
        with store.opened(self.path) as conn:
            store.replace_charges(conn, VIN, 0, 2**40, [_charge(cost=12.5, currency="EUR")], {})
            store.set_charge_cost(conn, VIN, "charge:L1NNSGHA0SB000000:2000", None)
            store.replace_charges(conn, VIN, 0, 2**40, [_charge()], {})
        self.assertIsNone(self._get()["cost"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
