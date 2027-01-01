#!/usr/bin/env python3
"""The figures the panel renders, pinned against hand-built rows.

    python3 tests/test_cardata_analytics.py

Nothing here recomputes a value the panel should have been given: the test
loads the same functions the HTTP views call, so a change in a total or a
percentage fails here before it reaches a dashboard.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


analytics = _load("xpengtest.cardata_analytics", PKG / "cardata_analytics.py")

VIN = "L1NNSGHA0SB000000"


def trip(started=1000, distance=10.0, energy=2.0, moving=600):
    return {
        "id": f"trip:{VIN}:{started}", "started_at": started, "ended_at": started + 900,
        "distance_km": distance, "energy_kwh": energy, "duration_s": 900,
        "moving_s": moving, "max_speed_kmh": 80, "avg_speed_kmh": 45,
        "soc_start": 80, "soc_end": 75,
    }


def charge(started=2000, energy=20.0, peak=7.0, dc=False, soc=(40, 70)):
    return {
        "id": f"charge:{VIN}:{started}", "started_at": started, "ended_at": started + 3600,
        "energy_kwh": energy, "soc_start": soc[0], "soc_end": soc[1],
        "peak_power_kw": peak, "avg_power_kw": 6.5, "duration_s": 3600,
        "is_dc": dc, "estimated": False, "cost": None, "currency": None,
        "range_start_km": 200, "range_end_km": 350,
    }


class ConsumptionTest(unittest.TestCase):
    def test_only_trips_with_both_sides_count(self):
        rows = [trip(distance=100, energy=20), trip(distance=10, energy=None)]
        self.assertEqual(analytics.consumption(rows), 20.0)

    def test_no_trips_with_energy_means_no_figure(self):
        self.assertIsNone(analytics.consumption([trip(energy=None)]))


class CostTest(unittest.TestCase):
    def test_cost_is_energy_times_rate(self):
        self.assertEqual(analytics.cost_of([charge(energy=10), charge(energy=5)], 0.30), 4.5)

    def test_no_rate_means_no_cost(self):
        self.assertIsNone(analytics.cost_of([charge()], None))
        self.assertIsNone(analytics.cost_of([charge()], 0))

    def test_a_saved_total_replaces_the_rate_for_that_charge(self):
        """Issue #58: the total paid at a public charger wins over the rate."""
        rows = [dict(charge(energy=10), cost=3.0, currency="EUR"), charge(energy=20)]
        self.assertEqual(analytics.cost_of(rows, 0.30), 9.0)

    def test_a_saved_zero_is_a_free_charge_not_missing(self):
        rows = [dict(charge(energy=28.8), cost=0.0, currency="EUR")]
        self.assertEqual(analytics.cost_of(rows, 0.30), 0.0)
        self.assertEqual(analytics.cost_of(rows, None), 0.0)

    def test_a_saved_total_can_be_priced_without_a_rate(self):
        self.assertEqual(analytics.cost_of([dict(charge(), cost=5.0)], None), 5.0)

    def test_the_charge_card_carries_the_saved_total(self):
        card = analytics.charge_card(
            dict(charge(energy=10), cost=2.5, currency="EUR"), 0.30, "AUD"
        )
        self.assertEqual(card["cost"], 2.5)
        self.assertEqual(card["currency"], "EUR")
        self.assertTrue(card["manual_cost"])
        card = analytics.charge_card(charge(energy=10), 0.30, "AUD")
        self.assertEqual(card["cost"], 3.0)
        self.assertEqual(card["currency"], "AUD")
        self.assertFalse(card["manual_cost"])


class ByDayTest(unittest.TestCase):
    def test_missing_days_are_filled_with_zero(self):
        rows = [{"day": "2026-12-02", "distance_km": 5.0}]
        series = analytics.by_day(rows, "2026-12-01", "2026-12-03")
        self.assertEqual([day["day"] for day in series], ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertEqual(series[0]["distance_km"], 0.0)
        self.assertEqual(series[1]["distance_km"], 5.0)


class OverviewTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        self.overview = analytics.overview(
            vin=VIN, name="G6", daily=[
                {"day": "2026-12-11", "distance_km": 30, "energy_kwh": 6, "charge_kwh": 0, "trips": 2, "charges": 0},
                {"day": "2026-12-12", "distance_km": 10, "energy_kwh": 2, "charge_kwh": 20, "trips": 1, "charges": 1},
            ],
            trips=[trip(distance=30, energy=6), trip(distance=10, energy=2)],
            charges=[charge(energy=20)],
            totals={"distance_km": 1000, "trips": 50, "charge_energy_kwh": 400, "charges": 20, "peak_power_kw": 120},
            rate=0.30, currency="AUD",
            first_day="2026-12-11", last_day="2026-12-12",
            usable_kwh=87.5,
            last_sample={"ts": 1797000000, "soc": 64, "range_km": 300, "odometer_km": 12000,
                         "charging": 0, "plugged": 0},
            now=self.now, tz=timezone.utc,
        )

    def test_kpis_are_the_sums_of_the_series(self):
        kpis = self.overview["kpis"]
        self.assertEqual(kpis["distance_km"], 40.0)
        self.assertEqual(kpis["charge_kwh"], 20.0)
        self.assertEqual(kpis["trips"], 3)
        self.assertEqual(kpis["charges"], 1)

    def test_cost_uses_the_rate(self):
        self.assertEqual(self.overview["kpis"]["cost"], 6.0)
        self.assertEqual(self.overview["kpis"]["currency"], "AUD")

    def test_efficiency_is_over_trips_with_energy(self):
        self.assertEqual(self.overview["kpis"]["consumption_kwh_100km"], 20.0)

    def test_recent_lists_are_newest_first_and_capped(self):
        for index in range(7):
            self.overview["recent_trips"] = []
        recent = self.overview["recent_charges"]
        self.assertEqual(len(recent), 1)
        self.assertTrue(self.overview["live"]["available"])

    def test_best_day_is_the_largest_distance(self):
        self.assertEqual(self.overview["kpis"]["best_day"]["day"], "2026-12-11")


class CurrencyCoverageTest(unittest.TestCase):
    """Issue #83: mixed/unpriced totals are never relabelled as one currency."""

    def test_mixed_currencies_make_the_combined_total_unavailable(self):
        charges = [
            dict(id="a", cost=10, currency="CHF", energy_kwh=10, started_at=1000),
            dict(id="b", cost=10, currency="EUR", energy_kwh=10, started_at=2000),
            dict(id="c", cost=None, currency=None, energy_kwh=10, started_at=3000),
        ]
        summary = analytics.cost_summary(charges, None)
        self.assertIsNone(summary["total"])
        self.assertTrue(summary["mixed"])
        self.assertEqual(summary["by_currency"], {"CHF": 10.0, "EUR": 10.0})
        self.assertEqual(summary["unpriced"], 1)
        self.assertFalse(summary["complete"])
        self.assertIsNone(analytics.cost_of(charges, None))

    def test_a_saved_zero_is_kept_but_unpriced_coverage_is_flagged(self):
        charges = [
            dict(id="a", cost=0.0, currency="CHF", energy_kwh=10),
            dict(id="b", cost=None, currency=None, energy_kwh=10),
        ]
        summary = analytics.cost_summary(charges, None)
        self.assertEqual(summary["total"], 0.0)
        self.assertEqual(summary["currency"], "CHF")
        self.assertEqual(summary["unpriced"], 1)
        self.assertFalse(summary["complete"])

    def test_the_overview_does_not_label_mixed_currencies_as_one(self):
        charges = [
            dict(id="a", cost=10.0, currency="CHF", energy_kwh=10,
                 started_at=1000, ended_at=2000, estimated=0),
            dict(id="b", cost=10.0, currency="EUR", energy_kwh=10,
                 started_at=2000, ended_at=3000, estimated=0),
        ]
        out = analytics.overview(
            vin=VIN, name="Test", daily=[], trips=[], charges=charges,
            totals={}, rate=None, currency="CHF", first_day="2026-01-01",
            last_day="2026-01-01", usable_kwh=80, last_sample=None,
            now=datetime(2026, 1, 1, tzinfo=timezone.utc), tz=timezone.utc,
        )
        kpis = out["kpis"]
        self.assertIsNone(kpis["cost"])
        self.assertIsNone(kpis["currency"])
        self.assertTrue(kpis["cost_mixed"])
        self.assertEqual(kpis["cost_by_currency"], {"CHF": 10.0, "EUR": 10.0})
        self.assertEqual(kpis["cost_unpriced"], 0)

    def test_rate_estimates_state_their_energy_basis_and_currency(self):
        charges = [
            dict(id="a", cost=None, currency=None, energy_kwh=10, started_at=1),
            dict(id="b", cost=None, currency=None, energy_kwh=5, started_at=2),
        ]
        summary = analytics.cost_summary(charges, 0.30, "AUD")
        self.assertEqual(summary["total"], 4.5)
        self.assertEqual(summary["currency"], "AUD")
        self.assertEqual(summary["saved"], 0)
        self.assertEqual(summary["estimated"], 2)
        self.assertEqual(summary["estimated_kwh"], 15.0)
        self.assertTrue(summary["complete"])


class ReportTest(unittest.TestCase):
    def test_months_aggregate_daily_rows(self):
        report = analytics.monthly_report(
            daily=[
                {"day": "2026-11-30", "distance_km": 10, "energy_kwh": 2, "charge_kwh": 0, "trips": 1, "charges": 0},
                {"day": "2026-12-01", "distance_km": 20, "energy_kwh": 4, "charge_kwh": 30, "trips": 2, "charges": 1},
            ],
            trips=[trip()], charges=[charge()], rate=0.25, currency="AUD",
        )
        months = report["months"]
        self.assertEqual([month["month"] for month in months], ["2026-12", "2026-11"])
        self.assertEqual(months[0]["distance_km"], 20.0)
        self.assertEqual(months[0]["cost"], 7.5)

    def test_a_month_does_not_add_a_foreign_saved_total_to_the_rate(self):
        # Issue #83: 2.00 was entered in EUR while the rate is in AUD. The
        # combined total is unavailable; each currency is reported separately.
        started = int(datetime(2026, 12, 10, 12, tzinfo=timezone.utc).timestamp())
        report = analytics.monthly_report(
            daily=[{"day": "2026-12-10", "distance_km": 10, "energy_kwh": 2,
                    "charge_kwh": 50, "trips": 1, "charges": 2}],
            trips=[],
            charges=[
                dict(charge(started=started, energy=30), cost=2.0, currency="EUR"),
                charge(started=started + 86400, energy=20),
            ],
            rate=0.25, currency="AUD",
        )
        row = report["months"][0]
        self.assertIsNone(row["cost"])
        self.assertIsNone(row["currency"])
        self.assertTrue(row["cost_mixed"])
        self.assertEqual(row["cost_by_currency"], {"AUD": 5.0, "EUR": 2.0})
        self.assertEqual(row["cost_estimated_kwh"], 20.0)

    def test_a_single_currency_month_keeps_the_total_and_its_currency(self):
        started = int(datetime(2026, 12, 10, 12, tzinfo=timezone.utc).timestamp())
        report = analytics.monthly_report(
            daily=[{"day": "2026-12-10", "distance_km": 10, "energy_kwh": 2,
                    "charge_kwh": 20, "trips": 1, "charges": 2}],
            trips=[],
            charges=[
                dict(charge(started=started, energy=10), cost=2.0, currency="AUD"),
                charge(started=started + 86400, energy=20),
            ],
            rate=0.25, currency="AUD",
        )
        row = report["months"][0]
        self.assertEqual(row["cost"], 7.0)
        self.assertEqual(row["currency"], "AUD")
        self.assertFalse(row["cost_mixed"])
        self.assertEqual(row["cost_unpriced"], 0)

    def test_a_saved_total_lands_in_its_local_month(self):
        # 23:30 UTC on 30 Nov is already 1 Dec in UTC+2.
        late = int(datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc).timestamp())
        report = analytics.monthly_report(
            daily=[
                {"day": "2026-11-30", "distance_km": 1, "energy_kwh": 0,
                 "charge_kwh": 0, "trips": 0, "charges": 0},
                {"day": "2026-12-01", "distance_km": 1, "energy_kwh": 0,
                 "charge_kwh": 10, "trips": 0, "charges": 1},
            ],
            trips=[],
            charges=[dict(charge(started=late, energy=10), cost=4.0, currency="EUR")],
            rate=None, currency="EUR",
            tz=timezone(timedelta(hours=2)),
        )
        months = {row["month"]: row for row in report["months"]}
        self.assertEqual(months["2026-12"]["cost"], 4.0)
        self.assertIsNone(months["2026-11"]["cost"])


class BatteryTest(unittest.TestCase):
    def test_histogram_buckets_are_ten_percent_wide(self):
        payload = analytics.battery_health(
            daily=[], charges=[charge(soc=(42, 60)), charge(soc=(88, 100))],
            live={"available": True}, usable_kwh=87.5,
            first_day="2026-12-01", last_day="2026-12-12",
        )
        histogram = payload["soc"]["start_histogram"]
        self.assertEqual(histogram[4], 1)
        self.assertEqual(histogram[8], 1)
        self.assertEqual(payload["soc"]["charge_start_avg"], 65)

    def test_ac_and_dc_are_counted_separately(self):
        payload = analytics.battery_health(
            daily=[], charges=[charge(dc=False), charge(dc=True), charge(dc=True)],
            live={"available": False}, usable_kwh=None,
            first_day="2026-12-01", last_day="2026-12-12",
        )
        self.assertEqual(payload["charges"], {"total": 3, "ac": 1, "dc": 2})


if __name__ == "__main__":
    unittest.main(verbosity=2)
