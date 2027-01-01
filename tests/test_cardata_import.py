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
import json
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
    operation_start_offset: int = 0,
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
        writer.writerow([START + 7200 + operation_start_offset + offset, vin, 50,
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


class ReplacementTest(unittest.TestCase):
    """Issues #70 and #72: a fuller session wins, and a manual price moves with it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = f"{self.tmp.name}/cardata.db"
        self.directory = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name: str, data: bytes) -> str:
        path = os.path.join(self.directory, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def _import(self, path: str):
        return importer.import_zip(
            path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )

    def _rows(self):
        with store.opened(self.store_path) as conn:
            return (
                store.trips_between(conn, VIN, 0, 2**40),
                store.charges_between(conn, VIN, 0, 2**40),
            )

    def _live_charge(self, **overrides):
        row = {
            "id": f"charge:{VIN}:{START - 60}", "vin": VIN,
            "started_at": START - 60, "ended_at": START + 5425,
            "energy_kwh": 9.0, "soc_start": 40, "soc_end": 50,
            "range_start_km": None, "range_end_km": None,
            "peak_power_kw": 7.0, "avg_power_kw": 7.0,
            "duration_s": 5485, "is_dc": 0, "odometer_km": None,
            "cost": None, "currency": None,
            "start_lat": None, "start_lon": None, "estimated": 1,
        }
        row.update(overrides)
        return row

    def _export_charge(self, charge_id: str, started: int, ended: int, **overrides):
        row = {
            "id": charge_id, "vin": VIN, "started_at": started, "ended_at": ended,
            "energy_kwh": 5.0, "soc_start": 40, "soc_end": 50,
            "range_start_km": None, "range_end_km": None,
            "peak_power_kw": 7.0, "avg_power_kw": 7.0,
            "duration_s": ended - started, "is_dc": 0, "odometer_km": None,
            "cost": None, "currency": None,
            "start_lat": None, "start_lon": None, "estimated": 1,
            "energy_input_kwh": 5.0, "pack_volt_start": None,
            "pack_volt_end": None, "pack_volt_min": None, "pack_volt_max": None,
            "pack_volt_mean": None, "pack_temp_min": None, "pack_temp_max": None,
            "coverage": 1.0, "implied_pack_kwh": None,
        }
        row.update(overrides)
        return row

    def test_a_shorter_export_imported_last_does_not_replace_the_full_session(self):
        full = self._write("full.zip", export_zip())
        prefix = self._write(
            "prefix.zip", export_zip(power_seconds=600, operation_seconds=121)
        )
        self.assertIsNone(self._import(full)["error"])
        full_trips, full_charges = self._rows()
        result = self._import(prefix)
        self.assertIsNone(result["error"])
        self.assertEqual(result["trips"], 0)
        self.assertEqual(result["charges"], 0)
        self.assertEqual(result["conflicts"], 0)
        trips, charges = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)
        self.assertEqual(trips[0]["ended_at"], full_trips[0]["ended_at"])
        self.assertEqual(charges[0]["ended_at"], full_charges[0]["ended_at"])

    def test_a_fuller_export_replaces_a_prefix_and_keeps_a_manual_price(self):
        prefix = self._write(
            "prefix.zip", export_zip(power_seconds=600, operation_seconds=121)
        )
        full = self._write("full.zip", export_zip())
        self.assertIsNone(self._import(prefix)["error"])
        prefix_trips, prefix_charges = self._rows()
        with store.opened(self.store_path) as conn:
            self.assertTrue(store.set_charge_cost(
                conn, VIN, prefix_charges[0]["id"], 12.5, "EUR"
            ))
        result = self._import(full)
        self.assertIsNone(result["error"])
        self.assertEqual(result["charges"], 1)
        trips, charges = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)
        self.assertLess(prefix_trips[0]["ended_at"], trips[0]["ended_at"])
        self.assertLess(prefix_charges[0]["ended_at"], charges[0]["ended_at"])
        self.assertEqual(charges[0]["cost"], 12.5)
        self.assertEqual(charges[0]["currency"], "EUR")

    def test_a_saved_zero_price_survives_a_zip_replacement(self):
        prefix = self._write(
            "prefix.zip", export_zip(power_seconds=600, operation_seconds=121)
        )
        full = self._write("full.zip", export_zip())
        self._import(prefix)
        _, prefix_charges = self._rows()
        with store.opened(self.store_path) as conn:
            store.set_charge_cost(conn, VIN, prefix_charges[0]["id"], 0.0, "EUR")
        self._import(full)
        _, charges = self._rows()
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["cost"], 0.0)
        self.assertEqual(charges[0]["currency"], "EUR")

    def test_a_manual_price_on_a_live_charge_moves_to_the_measured_export(self):
        with store.opened(self.store_path) as conn:
            store.replace_charges(
                conn, VIN, 0, 2**40,
                [self._live_charge(cost=0.0, currency="EUR")], {},
            )
        result = self._import(self._write("full.zip", export_zip()))
        self.assertIsNone(result["error"])
        _, charges = self._rows()
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["origin"], "export")
        self.assertEqual(charges[0]["cost"], 0.0)
        self.assertEqual(charges[0]["currency"], "EUR")
        self.assertEqual(result["conflicts"], 0)

    def test_a_conflicting_live_price_is_kept_not_overwritten(self):
        prefix = self._write(
            "prefix.zip", export_zip(power_seconds=600, operation_seconds=121)
        )
        full = self._write("full.zip", export_zip())
        self._import(prefix)
        _, prefix_charges = self._rows()
        with store.opened(self.store_path) as conn:
            store.set_charge_cost(conn, VIN, prefix_charges[0]["id"], 6.0, "EUR")
            store.replace_charges(
                conn, VIN, 0, 2**40,
                [self._live_charge(cost=4.0, currency="EUR")], {},
            )
        result = self._import(full)
        self.assertIsNone(result["error"])
        self.assertEqual(result["conflicts"], 1)
        _, charges = self._rows()
        self.assertEqual(len(charges), 2)
        prices = {
            (row["origin"], row["cost"], row["currency"]) for row in charges
        }
        self.assertEqual(
            prices,
            {("export", 6.0, "EUR"), ("live", 4.0, "EUR")},
        )

    def test_two_different_manual_prices_on_matching_export_rows_is_a_conflict(self):
        with store.opened(self.store_path) as conn:
            store.upsert_export_charges(conn, [
                self._export_charge(
                    f"export:charge:{VIN}:{START}", START, START + 1000,
                    cost=5.0, currency="EUR",
                ),
                self._export_charge(
                    f"export:charge:{VIN}:{START + 500}", START + 500, START + 1500,
                    cost=7.0, currency="EUR",
                ),
            ])
        result = self._import(self._write("full.zip", export_zip()))
        self.assertIsNone(result["error"])
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(result["charges"], 0)
        _, charges = self._rows()
        self.assertEqual(len(charges), 2)
        self.assertEqual(
            sorted(row["cost"] for row in charges), [5.0, 7.0]
        )

    def test_a_non_contained_overlap_is_a_conflict(self):
        full = self._write("full.zip", export_zip())
        shifted = self._write(
            "shifted.zip",
            export_zip(operation_seconds=1800, operation_start_offset=600),
        )
        self._import(full)
        full_trips, _ = self._rows()
        result = self._import(shifted)
        self.assertIsNone(result["error"])
        self.assertEqual(result["conflicts"], 1)
        trips, _ = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["ended_at"], full_trips[0]["ended_at"])


class ExportPackEnergySignTest(unittest.TestCase):
    """Issue #73: pack energy is the signed net, not absolute-current throughput."""

    def _parse(self, currents):
        power = io.StringIO()
        writer = csv.writer(power)
        writer.writerow(POWER_HEADER)
        for index, current in enumerate(currents):
            writer.writerow([
                START + index * 5, VIN, "F30", 400, current, 7.0, 50, 25, 24, 300,
            ])
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(
                "export_20261101_driving_power_energy_di.csv", power.getvalue()
            )
        return package.cardata_export.parse_export_bytes(buffer.getvalue())

    def test_equal_charge_and_discharge_intervals_have_zero_net_cell_energy(self):
        # 25 samples (120 s of intervals): 60 s charging at -10 A, 60 s
        # discharging at +10 A, all at 400 V with the charger input still on.
        currents = [-10 if index < 12 else 10 for index in range(25)]
        sessions = self._parse(currents)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertAlmostEqual(session.energy_dc_kwh, 0.0, places=6)
        self.assertGreater(session.energy_input_kwh, 0.2)

    def test_a_discharge_interval_subtracts_from_the_pack_energy(self):
        # 11 negative samples and 6 positive: 55 s charging, 25 s discharging.
        # Net 4 kW x 30 s / 3600 = 0.0333 kWh; absolute current would say
        # 4 kW x 80 s = 0.0889 kWh. Charger input stays an independent 7 kW.
        sessions = self._parse([-10] * 11 + [10] * 6)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertAlmostEqual(session.energy_dc_kwh, 4.0 * 30 / 3600, places=3)
        self.assertAlmostEqual(session.energy_input_kwh, 7.0 * 80 / 3600, places=3)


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
    """Issue #71: never skip a ZIP on an assumed coverage window."""

    def test_most_days_archived_does_not_skip_a_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_path = f"{tmp}/cardata.db"
            with store.opened(store_path) as conn:
                # 26 days ending 31 Oct, missing the ZIP's own end day (1 Nov).
                for offset in range(26):
                    ts = int(
                        datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
                    ) - offset * 86400
                    store.insert_export_samples(conn, [(VIN, ts, "power", "{}")])
            incoming = os.path.join(tmp, "incoming")
            os.makedirs(incoming)
            path = os.path.join(incoming, "2026-11-01-1200-abc.zip")
            with open(path, "wb") as handle:
                handle.write(export_zip())
            runner = importer.CardataImporter(
                store_path=store_path, vin=VIN, directory=incoming, tz=timezone.utc
            )
            runner._queue_next()
            self.assertEqual(runner._queue.get_nowait(), path)
            self.assertTrue(os.path.isfile(path))
            self.assertFalse(
                os.path.exists(os.path.join(incoming, "covered", os.path.basename(path)))
            )

    def test_only_a_previously_imported_digest_is_skipped(self):
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            store_path = f"{tmp}/cardata.db"
            source = os.path.join(tmp, "export.zip")
            with open(source, "wb") as handle:
                handle.write(export_zip())
            imported = importer.import_zip(
                source, store_path=store_path, vin=VIN, tz=timezone.utc
            )
            self.assertIsNone(imported["error"])
            incoming = os.path.join(tmp, "incoming")
            os.makedirs(incoming)
            duplicate = os.path.join(incoming, "2026-11-01-export.zip")
            shutil.copyfile(source, duplicate)
            runner = importer.CardataImporter(
                store_path=store_path, vin=VIN, directory=incoming, tz=timezone.utc
            )
            runner._queue_next()
            self.assertTrue(runner._queue.empty())
            self.assertFalse(os.path.exists(duplicate))
            self.assertTrue(os.path.isfile(
                os.path.join(incoming, "covered", os.path.basename(duplicate))
            ))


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


class EvconduitWatermarkTest(unittest.TestCase):
    """Issue #75: a failed older file must stay discoverable."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = os.path.join(self.tmp.name, "pull.db")
        self.directory = os.path.join(self.tmp.name, "imports")
        os.makedirs(self.directory)
        importer_module = package.cardata_importer
        self.importer = importer_module.CardataImporter(
            store_path=self.store_path,
            vin=VIN,
            directory=self.directory,
            tz=timezone.utc,
            evconduit_enabled=True,
            evconduit_key="synthetic-key",
        )
        store = package.cardata_store
        with store.opened(self.store_path) as conn:
            store.set_meta(conn, importer_module._WATERMARK_KEY,
                           "2026-01-01T00:00:00Z")
            store.set_meta(conn, importer_module._SEEN_KEY, "[]")

    def tearDown(self):
        self.tmp.cleanup()

    def _file(self, file_id, updated_at):
        return package.cardata_evconduit.ExportFile(
            id=file_id, status="ready", origin="api",
            data_to="2026-01-01T00:00:00Z", updated_at=updated_at,
            requested_at=updated_at, filename=f"{file_id}.zip", file_bytes=10,
            file_available=True, download_url=f"https://example.test/{file_id}",
            parse_error=None,
        )

    def _run_pull(self, rows, *, fail_download=None, fail_process=None,
                  pages=None):
        evc = package.cardata_evconduit
        importer_module = package.cardata_importer
        original_fetch = evc.fetch_page
        original_download = evc.download
        queries = []

        def fetch(base, key, *, updated_since=None, cursor=None, user_agent=None):
            queries.append(updated_since)
            if pages is not None:
                return pages(updated_since, cursor)
            selected = sorted(
                (row for row in rows if row.updated_at >= updated_since),
                key=lambda row: row.updated_at,
            )
            return selected, False, None

        def download(url, destination, *, user_agent=None):
            name = url.rsplit("/", 1)[-1]
            if fail_download and name in fail_download:
                raise evc.EvconduitError("synthetic download failure")
            with open(destination, "wb") as handle:
                handle.write(b"PK\x05\x06" + b"\x00" * 18)

        self.importer._process = lambda path: not (
            fail_process and os.path.basename(path) in fail_process
        )
        evc.fetch_page = fetch
        evc.download = download
        try:
            result = self.importer.pull_evconduit()
        finally:
            evc.fetch_page = original_fetch
            evc.download = original_download
        return result, queries

    def _meta(self):
        store = package.cardata_store
        with store.opened_read(self.store_path) as conn:
            return (
                store.get_meta(conn, package.cardata_importer._WATERMARK_KEY),
                json.loads(store.get_meta(conn, package.cardata_importer._SEEN_KEY) or "[]"),
            )

    def _older_then_newer(self, *, fail_process=False):
        rows = [
            self._file("older", "2026-01-01T01:00:00Z"),
            self._file("newer", "2026-01-01T03:00:00Z"),
        ]
        fail = {"evconduit-older.zip"} if fail_process else None
        result, queries = self._run_pull(
            rows,
            fail_download=None if fail_process else {"older"},
            fail_process=fail,
        )
        self.assertEqual(result["checked"], 2)
        self.assertEqual(result["downloaded"], 1)
        self.assertIsNotNone(result["error"])
        self.assertEqual(result["unresolved"], 1)
        watermark, seen = self._meta()
        self.assertEqual(seen, ["newer"])
        # The boundary is before the failed older row, so the next query lists
        # it again - it is never stranded behind the newer success.
        self.assertLessEqual(watermark, "2026-01-01T00:55:00Z")
        self.assertEqual(queries, ["2026-01-01T00:00:00Z"])

        result2, queries2 = self._run_pull(rows)
        self.assertEqual(queries2, [watermark])
        # Older retried and succeeded; newer was skipped as an exact repeat.
        self.assertEqual(result2["downloaded"], 1)
        self.assertEqual(result2["skipped"], 1)
        self.assertEqual(result2["unresolved"], 0)
        watermark2, seen2 = self._meta()
        self.assertEqual(seen2, ["newer", "older"])
        self.assertEqual(watermark2, "2026-01-01T02:55:00Z")

    def test_a_download_failure_does_not_advance_the_watermark_past_it(self):
        self._older_then_newer()

    def test_a_process_failure_does_not_advance_the_watermark_past_it(self):
        self._older_then_newer(fail_process=True)

    def test_a_partial_listing_holds_the_watermark_and_signals_incompleteness(self):
        rows = [self._file("older", "2026-01-01T01:00:00Z")]
        result, _ = self._run_pull(
            rows, pages=lambda since, cursor: (rows, True, None)
        )
        self.assertTrue(result["incomplete"])
        self.assertIn("incomplete", result["error"])
        watermark, seen = self._meta()
        self.assertEqual(watermark, "2026-01-01T00:00:00Z")
        # The successful item stays recorded (so it is not downloaded again),
        # but no progress boundary is persisted while pages are missing.
        self.assertEqual(seen, ["older"])
        self.assertEqual(result["downloaded"], 1)

    def test_a_fetch_failure_holds_the_watermark(self):
        evc = package.cardata_evconduit
        original = evc.fetch_page

        def fail(*args, **kwargs):
            raise evc.EvconduitError("synthetic list failure")

        evc.fetch_page = fail
        try:
            result = self.importer.pull_evconduit()
        finally:
            evc.fetch_page = original
        self.assertEqual(result["error"], "synthetic list failure")
        self.assertTrue(result["incomplete"])
        watermark, _ = self._meta()
        self.assertEqual(watermark, "2026-01-01T00:00:00Z")

    def test_watermarks_use_parsed_instants_not_lexical_strings(self):
        # 02:00+02:00 is 00:00Z, earlier than 01:00Z despite sorting later as
        # text. The newest instant must win.
        rows = [
            self._file("early", "2026-01-01T02:00:00+02:00"),
            self._file("later", "2026-01-01T01:00:00Z"),
        ]
        evc = package.cardata_evconduit
        self.assertEqual(evc.watermark_after(rows), "2026-01-01T00:55:00Z")
        self.assertEqual(evc.watermark_before(rows), "2025-12-31T23:55:00Z")


class StatsAvailabilityTest(unittest.TestCase):
    """Issue #85: status distinguishes busy/missing from an empty history."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = os.path.join(self.tmp.name, "stats.db")
        self.directory = os.path.join(self.tmp.name, "imports")
        os.makedirs(self.directory)
        self.store = package.cardata_store

    def tearDown(self):
        self.tmp.cleanup()

    def _importer(self, store_path=None):
        importer_module = package.cardata_importer
        return importer_module.CardataImporter(
            store_path=store_path or self.store_path, vin=VIN,
            directory=self.directory, tz=timezone.utc,
        )

    def test_an_active_writer_does_not_hide_the_history(self):
        with self.store.opened(self.store_path) as conn:
            conn.execute(
                "INSERT INTO trips(id,vin,started_at,ended_at,origin) "
                "VALUES('t',?,10,20,'export')", (VIN,),
            )
        old_timeout = self.store.BUSY_TIMEOUT_MS
        self.store.BUSY_TIMEOUT_MS = 15
        writer = self.store.connect(self.store_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO meta(key,value) VALUES('fixture','1')")
            stats = self._importer().stats
            self.assertTrue(stats["history_available"])
            self.assertIsNone(stats["history_error"])
            self.assertEqual(stats["imported_trips"], 1)
            writer.commit()
        finally:
            writer.close()
            self.store.BUSY_TIMEOUT_MS = old_timeout
        stats = self._importer().stats
        self.assertTrue(stats["history_available"])
        self.assertEqual(stats["imported_trips"], 1)

    def test_a_missing_store_is_reported_and_not_created(self):
        missing = os.path.join(self.tmp.name, "missing.db")
        stats = self._importer(missing).stats
        self.assertFalse(stats["history_available"])
        self.assertIn("unavailable", stats["history_error"])
        self.assertFalse(os.path.exists(missing))
        self.assertEqual(stats["imported_trips"], 0)

    def test_an_empty_initialized_store_is_available(self):
        with self.store.opened(self.store_path):
            pass
        stats = self._importer().stats
        self.assertTrue(stats["history_available"])
        self.assertIsNone(stats["history_error"])
        self.assertEqual(stats["imported_trips"], 0)
        self.assertEqual(stats["history"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
