#!/usr/bin/env python3
"""Backfill from a Data Act ZIP: parsing, mapping, dedupe and provenance.

    python3 tests/test_cardata_import.py

The ZIP is synthetic but uses the real export's column names and units, so this
exercises the vendored parser end to end rather than mocking its output. The
rules pinned here are the ones a re-import or an overlapping ZIP would violate:
nothing after local recording starts, and a live rebuild never deletes it.
"""
from __future__ import annotations

import csv
import importlib.util
import io
import os
import pathlib
import sqlite3
import sys
import tempfile
import types
import unittest
import zipfile
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()
VIN = "L1NNSGHA3SB800783"
START = int(datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc).timestamp())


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
    export_dir = PKG / "cardata_export"
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_export",
        export_dir / "__init__.py",
        submodule_search_locations=[str(export_dir)],
    )
    export = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_export"] = export
    spec.loader.exec_module(export)
    setattr(package, "cardata_export", export)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_evconduit", PKG / "cardata_evconduit.py"
    )
    evconduit = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_evconduit"] = evconduit
    spec.loader.exec_module(evconduit)
    setattr(package, "cardata_evconduit", evconduit)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_gps", PKG / "cardata_gps.py"
    )
    gps_module = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_gps"] = gps_module
    spec.loader.exec_module(gps_module)
    setattr(package, "cardata_gps", gps_module)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_importer", PKG / "cardata_importer.py"
    )
    importer = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_importer"] = importer
    spec.loader.exec_module(importer)
    setattr(package, "cardata_importer", importer)
    return package


package = _package()
store = package.cardata_store
importer = package.cardata_importer

POWER_HEADER = [
    "timer", "vin", "vmodel", "bms_battvolt", "bms_battcurr", "ldcu_chrgpwr",
    "ldcu_bms_soc_disp", "bms_batttempmax_gb", "bms_batttempmin_gb",
    "ldcu_dstbatdisp_dynamic",
]
OPERATION_HEADER = [
    "timer", "vin", "esp_vehspd", "cdcu_totalodometer", "ldcu_currentgearlev",
    "esp_vehlongaccel", "esp_vehlateralaccel", "eps_steeringangle",
]
STATUS_HEADER = [
    "timer", "vin", "ldcu_tpmsprfl", "ldcu_tpmsprfr", "ldcu_tpmsprrl",
    "ldcu_tpmsprrr",
]


def export_zip(
    *,
    vin: str = VIN,
    power_seconds: int = 5400,
    operation_seconds: int = 1200,
    one_status_vin: str | None = None,
    comment: bytes | None = None,
) -> bytes:
    """One 90-minute charge and one 20-minute drive, at the real 1 Hz.

    The keyword arguments build the variants the importer has to tell apart:
    a foreign VIN, a VIN that appears only in the status archive, a prefix of a
    session (shorter power/operation spans), or byte-different same content.
    """
    power = io.StringIO()
    writer = csv.writer(power)
    writer.writerow(POWER_HEADER)
    for offset in range(0, power_seconds, 5):  # charge 10:00-11:30 at 7 kW
        soc = 40 + 10 * offset / 5400
        writer.writerow([START + offset, vin, "F30", 400, -18, 7.0,
                         round(soc, 1), 25, 24, 300])
    for offset in range(0, 1200, 5):  # drive 12:00-12:20, 15 A out of the pack
        writer.writerow([START + 7200 + offset, vin, "F30", 400, 15, 0.0,
                         50, 25, 24, 250])

    operation = io.StringIO()
    writer = csv.writer(operation)
    writer.writerow(OPERATION_HEADER)
    for offset in range(0, operation_seconds, 5):
        writer.writerow([START + 7200 + offset, vin, 50,
                         1000 + offset * 50 / 3600, 1, 1.5, -0.8, 30])

    status = io.StringIO()
    writer = csv.writer(status)
    writer.writerow(STATUS_HEADER)
    for index, offset in enumerate(range(0, 5400, 60)):
        row_vin = vin
        if one_status_vin is not None and index == 0:
            row_vin = one_status_vin
        writer.writerow([START + offset, row_vin, 250, 251, 252, 253])

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("export_20261101_driving_power_energy_di.csv", power.getvalue())
        archive.writestr("export_20261101_driving_operation_di.csv", operation.getvalue())
        archive.writestr("export_20261101_driving_status_di.csv", status.getvalue())
        if comment is not None:
            archive.comment = comment
    return buffer.getvalue()


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = f"{self.tmp.name}/cardata.db"
        self.zip_path = f"{self.tmp.name}/export.zip"
        with open(self.zip_path, "wb") as handle:
            handle.write(export_zip())

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self):
        with store.opened(self.store_path) as conn:
            return (
                store.trips_between(conn, VIN, 0, 2**40),
                store.charges_between(conn, VIN, 0, 2**40),
            )

    def test_a_zip_becomes_trips_and_charges(self):
        result = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        self.assertIsNone(result["error"])
        self.assertEqual(result["trips"], 1)
        self.assertEqual(result["charges"], 1)
        self.assertGreater(result["archive"], 100)
        trips, charges = self._rows()
        self.assertEqual(trips[0]["origin"], "export")
        self.assertAlmostEqual(trips[0]["max_long_accel"], 1.5, places=2)
        self.assertAlmostEqual(trips[0]["max_lateral_accel"], 0.8, places=2)
        self.assertEqual(trips[0]["max_steer_angle"], 30.0)
        self.assertAlmostEqual(charges[0]["pack_volt_min"], 400.0, places=0)
        self.assertGreater(charges[0]["energy_input_kwh"], 10.0)
        self.assertAlmostEqual(trips[0]["distance_km"], 16.6, places=1)
        self.assertAlmostEqual(trips[0]["energy_kwh"], 2.0, places=1)
        self.assertEqual(trips[0]["started_at"], START + 7200)
        self.assertEqual(charges[0]["origin"], "export")
        self.assertAlmostEqual(charges[0]["energy_kwh"], 10.8, places=1)
        self.assertEqual(charges[0]["is_dc"], 0)

    def test_a_charge_keeps_its_curve(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        _, charges = self._rows()
        with store.opened(self.store_path) as conn:
            curve = store.charge_points(conn, charges[0]["id"])
        self.assertGreater(len(curve), 2)
        self.assertTrue(all(point["power_kw"] is not None for point in curve))

    def test_day_rollups_include_the_backfill(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        with store.opened(self.store_path) as conn:
            daily = store.daily_between(conn, VIN, "2026-11-01", "2026-11-01")
            self.assertGreater(store.export_sample_count(conn, VIN), 100)
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0]["trips"], 1)
        self.assertEqual(daily[0]["charges"], 1)

    def test_reimporting_the_same_zip_is_idempotent(self):
        first = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        second = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        trips, charges = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)
        self.assertIsNone(first.get("duplicate_of"))
        self.assertIsNotNone(second.get("duplicate_of"))
        with store.opened(self.store_path) as conn:
            self.assertEqual(len(store.imports_recent(conn)), 1)

    def test_the_imported_through_marker_moves_forward(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        with store.opened(self.store_path) as conn:
            marker = store.imported_through(conn, VIN)
        self.assertIsNotNone(marker)
        self.assertGreaterEqual(marker, START + 7200)

    def test_trips_after_the_first_live_sample_are_skipped(self):
        result = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN,
            tz=timezone.utc, live_since=START + 100,
        )
        self.assertEqual(result["trips"], 0)
        # A measured charge is better than the app's state of charge, even if
        # it overlaps live recording, so it is imported and supersedes.
        self.assertEqual(result["charges"], 1)

    def test_a_measured_export_charge_replaces_a_live_estimate(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN,
            tz=timezone.utc, live_since=START + 100,
        )
        _, exports = self._rows()
        self.assertEqual(len(exports), 1)
        export = exports[0]
        with store.opened(self.store_path) as conn:
            live = dict(export)
            live.update(
                id="charge:" + VIN + ":" + str(export["started_at"]),
                started_at=export["started_at"] - 60,
                ended_at=export["ended_at"] + 30,
                energy_kwh=1.0,
                origin="live",
            )
            store.replace_charges(conn, VIN, 0, 2**40, [live], {})
            self.assertTrue(
                store.charge_superseded_by_export(live, [export])
            )
            self.assertEqual(
                store.delete_superseded_live_charges(conn, VIN, [export]), 1
            )
            self.assertIsNone(store.charge(conn, VIN, live["id"]))
            self.assertIsNotNone(store.charge(conn, VIN, export["id"]))

    def test_a_partial_export_does_not_supersede_a_longer_live_charge(self):
        with store.opened(self.store_path) as conn:
            live = {
                "started_at": START, "ended_at": START + 10800,
                "origin": "live",
            }
            export = {
                "started_at": START, "ended_at": START + 5400,
                "origin": "export",
            }
            self.assertFalse(store.charge_superseded_by_export(live, [export]))

    def test_a_live_rebuild_does_not_delete_backfilled_rows(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        with store.opened(self.store_path) as conn:
            store.replace_trips(conn, VIN, 0, 2**40, [])
            store.replace_charges(conn, VIN, 0, 2**40, [])
        trips, charges = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)

    def test_a_broken_file_is_recorded_not_raised(self):
        bad = f"{self.tmp.name}/bad.zip"
        with open(bad, "wb") as handle:
            handle.write(b"not a zip")
        result = importer.import_zip(
            bad, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        self.assertIsNotNone(result["error"])
        with store.opened(self.store_path) as conn:
            history = store.imports_recent(conn)
        self.assertEqual(len(history), 1)
        self.assertIsNotNone(history[0]["error"])


class VinValidationTest(unittest.TestCase):
    """Issue #68: an archive is written only for the car it actually names."""

    OTHER = "L1NNSGHA3SB800784"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = f"{self.tmp.name}/cardata.db"
        self.zip_path = f"{self.tmp.name}/export.zip"

    def tearDown(self):
        self.tmp.cleanup()

    def _import(self, data: bytes):
        with open(self.zip_path, "wb") as handle:
            handle.write(data)
        return importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )

    def _nothing_written(self, result):
        with store.opened(self.store_path) as conn:
            self.assertEqual(store.trips_between(conn, VIN, 0, 2**40), [])
            self.assertEqual(store.charges_between(conn, VIN, 0, 2**40), [])
            self.assertEqual(store.export_sample_count(conn, VIN), 0)
            self.assertFalse(store.import_seen(conn, result["digest"]))
            history = store.imports_recent(conn)
        self.assertEqual(len(history), 1)
        self.assertIn("another vehicle", history[0]["error"])

    def test_a_zip_for_another_vehicle_is_rejected_before_writing(self):
        result = self._import(export_zip(vin=self.OTHER))
        self.assertIn("another vehicle", result["error"])
        self._nothing_written(result)

    def test_a_foreign_vin_only_in_the_status_archive_is_still_rejected(self):
        # Trips and charges come from the two session datasets and all name the
        # destination VIN; only one status archive row names the other car.
        result = self._import(export_zip(one_status_vin=self.OTHER))
        self.assertIn("another vehicle", result["error"])
        self._nothing_written(result)

    def test_a_masked_source_vin_matching_the_destination_is_accepted(self):
        masked = VIN[:3] + "****" + VIN[7:]
        result = self._import(export_zip(vin=masked))
        self.assertIsNone(result["error"])
        self.assertEqual(result["trips"], 1)
        self.assertEqual(result["charges"], 1)
        with store.opened(self.store_path) as conn:
            trips = store.trips_between(conn, VIN, 0, 2**40)
            self.assertEqual(len(trips), 1)


class ExportDateTest(unittest.TestCase):
    def test_daily_and_monthly_names(self):
        self.assertEqual(
            importer.export_date("2026-11-10-1418-47b04a03.zip", timezone.utc).isoformat(),
            "2026-11-10",
        )
        self.assertEqual(
            importer.export_date("2026-10.zip", timezone.utc).isoformat(),
            "2026-10-31",
        )
        self.assertIsNone(importer.export_date("archive.zip", timezone.utc))


class CoverageTest(unittest.TestCase):
    def test_a_window_with_most_days_archived_is_covered(self):
        from datetime import date

        with tempfile.TemporaryDirectory() as tmp:
            store_path = f"{tmp}/cardata.db"
            with store.opened(store_path) as conn:
                for offset in range(25):
                    ts = int(
                        datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp()
                    ) - offset * 86400
                    store.insert_export_samples(
                        conn, [(VIN, ts, "power", "{}")]
                    )
            runner = importer.CardataImporter(
                store_path=store_path, vin=VIN, directory=tmp, tz=timezone.utc
            )
            with store.opened(store_path) as conn:
                self.assertTrue(runner._window_covered(conn, date(2026, 11, 1)))
            with store.opened(store_path) as conn:
                self.assertFalse(runner._window_covered(conn, date(2026, 12, 20)))


class WatcherTest(unittest.TestCase):
    def test_a_zip_dropped_in_the_folder_is_imported(self):
        import shutil
        import time

        with tempfile.TemporaryDirectory() as tmp:
            store_path = f"{tmp}/cardata.db"
            watch = f"{tmp}/incoming"
            os.makedirs(watch)
            source = f"{tmp}/export.zip"
            with open(source, "wb") as handle:
                handle.write(export_zip())
            runner = importer.CardataImporter(
                store_path=store_path, vin=VIN, directory=watch, tz=timezone.utc
            )
            runner.start()
            try:
                shutil.copy(source, os.path.join(watch, "export.zip"))
                runner.request_scan()
                deadline = time.time() + 10
                trips = []
                while time.time() < deadline:
                    with store.opened(store_path) as conn:
                        trips = store.trips_between(conn, VIN, 0, 2**40)
                    if trips:
                        break
                    time.sleep(0.2)
                self.assertEqual(len(trips), 1)
                self.assertTrue(os.path.isfile(os.path.join(watch, "imported", "export.zip")))
                stats = runner.stats
                self.assertEqual(stats["imports"], 1)
                self.assertEqual(len(stats["history"]), 1)
            finally:
                runner.stop()


class MigrationTest(unittest.TestCase):
    def test_a_version_one_database_gains_provenance_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/old.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '1');
                CREATE TABLE trips (
                    id TEXT PRIMARY KEY, vin TEXT NOT NULL, started_at INTEGER NOT NULL,
                    ended_at INTEGER NOT NULL, distance_km REAL NOT NULL DEFAULT 0,
                    duration_s INTEGER NOT NULL DEFAULT 0, moving_s INTEGER NOT NULL DEFAULT 0,
                    energy_kwh REAL, soc_start REAL, soc_end REAL, odometer_start REAL,
                    odometer_end REAL, max_speed_kmh REAL, avg_speed_kmh REAL,
                    start_lat REAL, start_lon REAL, end_lat REAL, end_lon REAL,
                    points INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE charges (
                    id TEXT PRIMARY KEY, vin TEXT NOT NULL, started_at INTEGER NOT NULL,
                    ended_at INTEGER NOT NULL, energy_kwh REAL NOT NULL DEFAULT 0,
                    soc_start REAL, soc_end REAL, range_start_km REAL, range_end_km REAL,
                    peak_power_kw REAL, avg_power_kw REAL, duration_s INTEGER NOT NULL DEFAULT 0,
                    is_dc INTEGER NOT NULL DEFAULT 0, odometer_km REAL, cost REAL,
                    currency TEXT, start_lat REAL, start_lon REAL,
                    estimated INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                "INSERT INTO trips(id, vin, started_at, ended_at) VALUES('t', ?, 1, 2)",
                (VIN,),
            )
            conn.commit()
            conn.close()
            with store.opened(path) as conn:
                trip = conn.execute("SELECT origin, regen_kwh FROM trips").fetchone()
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(charges)")}
                version = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()["value"]
                trip_columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(trips)")
                }
        self.assertEqual(trip["origin"], "live")
        self.assertIsNone(trip["regen_kwh"])
        self.assertIn("origin", columns)
        self.assertIn("pack_volt_min", columns)
        self.assertIn("track_source", trip_columns)
        self.assertEqual(version, str(store.SCHEMA_VERSION))


if __name__ == "__main__":
    unittest.main(verbosity=2)
