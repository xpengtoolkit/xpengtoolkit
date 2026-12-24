#!/usr/bin/env python3
"""Parked-drain recording and the Parked tab's arithmetic.

    python3 tests/test_cardata_parked.py

The page answers one question - what drains the car while it stands - from
whole-percent charge readings, so the rules worth pinning are the ones that
keep a rounding step from being read as a 4 %/h drain: only long parks are
compared, a missing signal is not an "off", and a step too fast to be standby
drain is shown but left out of the rates.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


derive = _load("xpengtest.cardata_derive_parked", PKG / "cardata_derive.py")
analytics = _load("xpengtest.cardata_analytics_parked", PKG / "cardata_analytics.py")

VIN = "L1NNSGHA0SB000000"
CAPACITY = 80.0
TZ = timezone.utc
#: 2026-12-01T00:00Z, the first day the tests' period covers.
DEC1 = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())


def frame(
    *,
    soc=64,
    speed=0.0,
    shift=3,
    charging_state=0,
    xguard=None,
    trunk_power=None,
    hvac_on=None,
    quick_cool=None,
    quick_warm=None,
    driver_seat_heat=None,
    keep_warm=None,
    cabin=22.5,
):
    instant = {
        "charge": {"battery_soc": soc, "charging_state": charging_state,
                   "charge_gun_status": 0},
        "drive": {"shift_state": shift},
        "odometer": {"total_mileage": 12000.0, "avalible_driving_distance": 300.0},
        "ext": {"vehicleMode": 0},
        "hvac": {"hvac_inner_temp_float": cabin},
        "tpms": {},
    }
    if xguard is not None:
        instant["ext"]["soldier_camera_status"] = xguard
    if trunk_power is not None:
        instant["trunkPower"] = {"powerSwitch": trunk_power}
    if hvac_on is not None:
        instant["hvac"]["hvac_on"] = hvac_on
    if quick_cool is not None:
        instant["hvac"]["hvac_quick_cool_mode"] = quick_cool
    if quick_warm is not None:
        instant["hvac"]["hvac_quick_warm_mode"] = quick_warm
    if driver_seat_heat is not None:
        instant["seat"] = {"driver_seat_heat": driver_seat_heat}
    if keep_warm is not None:
        instant["charge"]["battery_keep_warm_status"] = keep_warm
    return {
        "vin": VIN,
        "msg_content": {
            "instant": instant,
            "interval": {"drive": {"speed": speed}, "charge": {"power": 0.0}},
        },
    }


def sample(ts, soc, **flags):
    row = derive.normalize_sample(frame(soc=soc, **flags), vin=VIN, ts=ts)
    assert row is not None
    return row


def episode(
    started,
    hours,
    drop_pct,
    *,
    xguard=None,
    trunk=None,
    hvac=None,
    cabin=None,
    plausible=True,
    grade=None,
    kind=None,
    observed_s=None,
    wakes=0,
    wakes_integration=0,
    wake_times=(),
):
    seconds = int(hours * 3600)
    flags = {}
    for key, share in (("xguard", xguard), ("trunk_power", trunk),
                       ("hvac", hvac), ("keep_warm", None)):
        flags[key] = {
            "seconds": 0 if share is None else int(share * seconds),
            "observed_s": 0 if share is None else (observed_s or seconds),
            "on_share": share,
        }
    return {
        "id": f"park:{VIN}:{started}",
        "vin": VIN,
        "started_at": started,
        "ended_at": started + seconds,
        "seconds": seconds,
        "soc_start": 60.0,
        "soc_end": 60.0 - drop_pct,
        "drain_pct": drop_pct,
        "drain_kwh": round(drop_pct / 100.0 * CAPACITY, 3),
        "rate_pct_per_h": round(drop_pct / hours, 3),
        "rate_kwh_per_h": round(drop_pct / hours / 100.0 * CAPACITY, 3),
        "plausible": plausible,
        "grade": grade or ("long" if hours >= 4 else "short"),
        "cabin_max_c": cabin,
        "cabin_mean_c": cabin,
        "hvac_kind": kind,
        "flags": flags,
        "samples": 2,
        "wakes": wakes,
        "wakes_integration": wakes_integration,
        "wake_times": list(wake_times),
    }


class CauseSignalTest(unittest.TestCase):
    def test_signals_are_read_from_the_snapshot(self):
        row = derive.normalize_sample(frame(
            xguard=1, trunk_power=0, hvac_on=1, quick_cool=1, keep_warm=1,
        ), vin=VIN, ts=1000)
        self.assertEqual(row["xguard"], 1)
        self.assertEqual(row["trunk_power"], 0)
        self.assertEqual(row["hvac"], 1)
        self.assertEqual(row["hvac_kind"], "cool")
        self.assertEqual(row["keep_warm"], 1)

    def test_a_silent_frame_is_unknown_not_off(self):
        row = derive.normalize_sample(frame(), vin=VIN, ts=1000)
        self.assertIsNone(row["xguard"])
        self.assertIsNone(row["trunk_power"])
        self.assertIsNone(row["hvac"])
        self.assertIsNone(row["keep_warm"])
        self.assertIsNone(row["hvac_kind"])

    def test_any_heated_seat_counts_as_climate_on(self):
        row = derive.normalize_sample(
            frame(driver_seat_heat=2), vin=VIN, ts=1000)
        self.assertEqual(row["hvac"], 1, "a heat level above zero is on")

    def test_quick_warm_is_reported_as_heating(self):
        row = derive.normalize_sample(
            frame(hvac_on=1, quick_warm=1), vin=VIN, ts=1000)
        self.assertEqual(row["hvac_kind"], "heat")


class ParkedEpisodeTest(unittest.TestCase):
    def test_a_run_of_parked_samples_becomes_one_episode(self):
        rows = [
            sample(0, 80, xguard=1),
            sample(900, 80, xguard=1),
            sample(1800, 79, xguard=1),
            sample(2700, 79, xguard=1),
        ]
        episodes = derive.segment_parked(rows, capacity_kwh=CAPACITY)
        self.assertEqual(len(episodes), 1)
        found = episodes[0]
        self.assertEqual(found["drain_pct"], 1.0)
        self.assertEqual(found["drain_kwh"], 0.8)
        self.assertEqual(found["grade"], "short")
        self.assertEqual(found["flags"]["xguard"]["on_share"], 1.0)

    def test_a_drive_ends_the_park_and_the_next_one_starts_after_it(self):
        rows = [
            sample(0, 80),
            sample(3600, 80),
            sample(7200, 79),
            sample(7300, 79, speed=55.0, shift=1),
            sample(9000, 79, speed=40.0, shift=1),
            sample(10000, 78),
            sample(13600, 78),
        ]
        episodes = derive.segment_parked(rows, capacity_kwh=CAPACITY)
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[0]["started_at"], 0)
        self.assertEqual(episodes[0]["ended_at"], 7200)
        self.assertEqual(episodes[1]["started_at"], 10000)

    def test_charging_ends_the_park(self):
        rows = [
            sample(0, 80),
            sample(3600, 80),
            sample(7200, 81, charging_state=2),
            sample(10800, 84, charging_state=2),
        ]
        episodes = derive.segment_parked(rows, capacity_kwh=CAPACITY)
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]["soc_end"], 80)

    def test_a_polled_drive_ends_the_park(self):
        """Issue #54: a REST-only stretch has no speed or gear, not even a park."""
        rows = [
            sample(0, 80),
            sample(3600, 80),
            dict(sample(4200, 80), shift=None, speed_kmh=None, odometer_km=12001.0),
            dict(sample(4800, 80), shift=None, speed_kmh=None, odometer_km=12002.0),
            dict(sample(5400, 79), odometer_km=12002.0),
            sample(10800, 78),
        ]
        episodes = derive.segment_parked(rows, capacity_kwh=CAPACITY)
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[0]["started_at"], 0)
        self.assertEqual(episodes[0]["ended_at"], 3600)
        self.assertEqual(episodes[1]["started_at"], 5400)

    def test_a_rest_only_charge_ends_the_park(self):
        """Issue #54: a charge the car did not push (SoC rising, no flag)."""
        rows = [
            sample(0, 80),
            sample(3600, 80),
            sample(7200, 81),          # +1 %, no charging flag: a charge
            sample(9000, 81),          # flat between the 1 % steps: still the charge
            sample(10800, 82),
            sample(14400, 82),
            sample(18000, 81),
        ]
        episodes = derive.segment_parked(rows, capacity_kwh=CAPACITY)
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[0]["ended_at"], 3600)
        self.assertEqual(episodes[0]["soc_end"], 80)
        self.assertEqual(episodes[1]["started_at"], 14400)

    def test_a_gap_inside_a_park_is_kept_because_the_car_was_asleep(self):
        rows = [sample(0, 80), sample(6 * 3600, 78), sample(12 * 3600, 77)]
        episodes = derive.segment_parked(rows, capacity_kwh=CAPACITY)
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]["drain_pct"], 3.0)
        self.assertAlmostEqual(episodes[0]["rate_pct_per_day"], 6.0, places=1)

    def test_a_park_too_short_to_measure_is_dropped(self):
        rows = [sample(0, 80), sample(900, 79)]
        self.assertEqual(derive.segment_parked(rows, capacity_kwh=CAPACITY), [])

    def test_a_rate_faster_than_standby_is_marked_implausible(self):
        rows = [sample(0, 90), sample(3600, 80)]
        found = derive.segment_parked(rows, capacity_kwh=CAPACITY)[0]
        self.assertFalse(found["plausible"], "10 % in an hour cannot be standby drain")
        self.assertEqual(found["grade"], "short")

    def test_flag_exposure_only_counts_reported_intervals(self):
        rows = [
            sample(0, 80, xguard=1),
            sample(3600, 80),                 # xguard not reported here
            sample(7200, 80, xguard=1),
        ]
        found = derive.segment_parked(rows, capacity_kwh=CAPACITY)[0]
        exposure = found["flags"]["xguard"]
        self.assertEqual(exposure["observed_s"], 3600, "only the last interval said")
        self.assertEqual(exposure["seconds"], 3600)
        self.assertEqual(exposure["on_share"], 1.0)


class ParkedAnalyticsTest(unittest.TestCase):
    def _payload(self, episodes, *, last_sample=None):
        return analytics.parked_drain(
            vin=VIN,
            name="G6",
            usable_kwh=CAPACITY,
            episodes=episodes,
            last_sample=last_sample,
            rate=0.30,
            currency="AUD",
            first_day="2026-12-01",
            last_day="2026-12-20",
            signals_since=DEC1,
            now=datetime(2026, 12, 20, 12, tzinfo=TZ),
            tz=TZ,
        )

    def test_totals_price_the_parked_energy(self):
        episodes = [
            episode(DEC1, 10, 2.0),
            episode(DEC1 + 86400, 8, 1.0),
        ]
        payload = self._payload(episodes)
        self.assertEqual(payload["totals"]["episodes"], 2)
        self.assertEqual(payload["totals"]["drain_pct"], 3.0)
        self.assertAlmostEqual(payload["totals"]["drain_kwh"], 2.4, places=2)
        self.assertAlmostEqual(payload["totals"]["cost"], 0.72, places=2)
        self.assertAlmostEqual(payload["totals"]["rate_pct_per_day"], 4.0, places=1)

    def test_implausible_sessions_are_shown_but_not_counted(self):
        episodes = [
            episode(DEC1, 10, 2.0),
            episode(DEC1 + 86400, 5, 9.0, plausible=False),
        ]
        payload = self._payload(episodes)
        self.assertEqual(payload["totals"]["episodes"], 1)
        self.assertEqual(payload["totals"]["excluded"], 1)
        self.assertEqual(len(payload["episodes"]), 2)

    def test_a_session_that_crosses_midnight_is_split_across_the_days(self):
        # 2026-12-02T20:00Z to 2026-12-03T04:00Z, 2 % over 8 h.
        episodes = [episode(DEC1 + 86400 + 20 * 3600, 8, 2.0)]
        payload = self._payload(episodes)
        by_day = {row["day"]: row for row in payload["daily"]}
        self.assertAlmostEqual(by_day["2026-12-02"]["drain_pct"], 1.0, places=2)
        self.assertAlmostEqual(by_day["2026-12-03"]["drain_pct"], 1.0, places=2)
        self.assertEqual(by_day["2026-12-02"]["episodes"], 1)
        self.assertEqual(by_day["2026-12-03"]["episodes"], 0)

    def test_a_condition_that_ran_throughout_compares_on_against_off(self):
        # Three long nights with X-Guard on at 3 %/day, three without at 1 %/day.
        episodes = []
        start = DEC1
        for index in range(3):
            episodes.append(episode(start + index * 86400, 8, 2.4, xguard=1.0))
        for index in range(3):
            episodes.append(episode(start + (index + 10) * 86400, 8, 0.8, xguard=0.0))
        payload = self._payload(episodes)
        condition = next(row for row in payload["conditions"] if row["key"] == "xguard")
        self.assertEqual(condition["verdict"], "higher")
        self.assertAlmostEqual(condition["on"]["rate_pct_per_day"], 7.2, places=1)
        self.assertAlmostEqual(condition["off"]["rate_pct_per_day"], 2.4, places=1)
        self.assertTrue(any("X-Guard" in line for line in payload["findings"]))

    def test_a_signal_read_at_the_end_of_a_long_park_does_not_speak_for_it(self):
        # Schema 5 arrives mid-park: only the last 15 minutes reported anything.
        payload = self._payload([episode(DEC1, 19, 3.0, xguard=0.0, observed_s=900)])
        self.assertEqual(payload["conditions"], [])
        self.assertEqual(payload["combinations"], [])

    def test_a_park_that_was_half_on_is_not_evidence_for_either_side(self):
        episodes = [
            episode(DEC1, 8, 2.0, xguard=0.5),
            episode(DEC1 + 86400, 8, 1.0, xguard=0.0),
            episode(DEC1 + 2 * 86400, 8, 1.0, xguard=0.0),
        ]
        payload = self._payload(episodes)
        condition = next(row for row in payload["conditions"] if row["key"] == "xguard")
        self.assertEqual(condition["on"]["episodes"], 0)
        self.assertEqual(condition["off"]["episodes"], 2)
        self.assertEqual(condition["verdict"], "insufficient")

    def test_a_condition_with_no_reported_signal_is_not_invented(self):
        payload = self._payload([episode(DEC1, 8, 1.0)])
        keys = {row["key"] for row in payload["conditions"]}
        self.assertNotIn("xguard", keys)
        self.assertNotIn("trunk_power", keys)

    def test_guard_and_socket_are_compared_as_a_pair(self):
        episodes = [
            episode(DEC1, 8, 2.0, xguard=1.0, trunk=1.0),
            episode(DEC1 + 86400, 8, 1.5, xguard=1.0, trunk=0.0),
            episode(DEC1 + 2 * 86400, 8, 1.0, xguard=0.0, trunk=0.0),
        ]
        payload = self._payload(episodes)
        labels = [row["label"] for row in payload["combinations"]]
        self.assertIn("X-Guard + 12 V socket", labels)
        self.assertIn("X-Guard only", labels)
        self.assertIn("neither recorded", labels)

    def test_the_current_park_is_marked_ongoing(self):
        started = DEC1 + 86400
        found = episode(started, 8, 1.0, xguard=1.0)
        last = sample(started + 8 * 3600, 59, xguard=1)
        payload = self._payload([found], last_sample=last)
        self.assertTrue(payload["episodes"][0]["ongoing"])
        self.assertEqual(payload["live"]["parked_since"], started)
        self.assertEqual(payload["live"]["xguard"], 1)

    def test_signals_before_the_schema_are_reported_as_missing(self):
        payload = analytics.parked_drain(
            vin=VIN, name=None, usable_kwh=CAPACITY, episodes=[],
            last_sample=None, rate=None, currency="AUD",
            first_day="2026-12-01", last_day="2026-12-02",
            signals_since=None, now=datetime(2026, 12, 2, tzinfo=TZ), tz=TZ,
        )
        self.assertFalse(payload["signals"]["recorded"])
        self.assertFalse(payload["live"]["available"])
        self.assertEqual(payload["daily"][0]["drain_pct"], 0.0)


class WakeTest(unittest.TestCase):
    """A wake is a full state after a quiet gap, and nothing cheaper."""

    def _wake(self, previous, at, *, kind="full", sample_row=None, **kwargs):
        row = sample_row if sample_row is not None else sample(at, 70)
        return derive.wake_row(previous, at, row, kind=kind, **kwargs)

    def test_a_full_state_after_a_gap_is_a_wake(self):
        found = self._wake(0, 3600, frame_bytes=4909, mode=1)
        self.assertIsNotNone(found)
        self.assertEqual(found["kind"], "full")
        self.assertEqual(found["gap_s"], 3600)
        self.assertEqual(found["bytes"], 4909)
        self.assertEqual(found["source"], "car")

    def test_a_partial_is_not_a_wake(self):
        self.assertIsNone(self._wake(0, 3600, kind="partial"))

    def test_a_full_state_after_only_a_minute_is_still_the_same_wake(self):
        self.assertIsNone(self._wake(0, 60))

    def test_a_moving_car_is_not_waking_from_a_park(self):
        driving = sample(3600, 70, speed=55.0, shift=1)
        self.assertIsNone(self._wake(0, 3600, sample_row=driving))

    def test_a_charging_car_is_not_waking_from_a_park(self):
        charging = sample(3600, 70, charging_state=2)
        self.assertIsNone(self._wake(0, 3600, sample_row=charging))

    def test_a_full_state_right_after_a_stub_is_a_wake(self):
        found = self._wake(0, 120, since_stub=30)
        self.assertIsNotNone(found, "a stub means the car was asleep a moment ago")
        self.assertEqual(found["gap_s"], 120)

    def test_a_stale_stub_does_not_replace_the_gap(self):
        self.assertIsNone(self._wake(0, 120, since_stub=1200))

    def test_a_second_full_state_in_the_same_burst_is_not_a_second_wake(self):
        self.assertIsNone(self._wake(0, 3600, previous_wake_ts=3600 - 200))

    def test_a_force_upload_just_before_the_wake_is_credited(self):
        found = self._wake(0, 3600, query_kind="force_upload", query_at=3600 - 60)
        self.assertEqual(found["source"], "integration")

    def test_a_passive_query_does_not_take_credit_for_a_wake(self):
        found = self._wake(0, 3600, query_kind="passive", query_at=3600 - 60)
        self.assertEqual(found["source"], "car")

    def test_an_old_force_upload_does_not_take_credit(self):
        found = self._wake(0, 3600, query_kind="force_upload", query_at=3600 - 900)
        self.assertEqual(found["source"], "car")


class ParkedWakeTest(unittest.TestCase):
    def test_wakes_land_in_the_session_they_fall_in(self):
        rows = [sample(0, 80), sample(3600, 80), sample(7200, 79)]
        wakes = [
            {"ts": 100, "source": "car"},
            {"ts": 1800, "source": "integration"},
            {"ts": 9000, "source": "car"},   # after the session ended
        ]
        found = derive.segment_parked(rows, capacity_kwh=CAPACITY, wakes=wakes)
        self.assertEqual(found[0]["wakes"], 2)
        self.assertEqual(found[0]["wakes_integration"], 1)
        self.assertEqual(found[0]["wake_times"], [100, 1800])


class ParkedWakeAnalyticsTest(unittest.TestCase):
    def _payload(self, episodes, *, wakes_since=DEC1):
        return analytics.parked_drain(
            vin=VIN,
            name="G6",
            usable_kwh=CAPACITY,
            episodes=episodes,
            last_sample=None,
            rate=0.30,
            currency="AUD",
            first_day="2026-12-01",
            last_day="2026-12-03",
            signals_since=DEC1,
            wakes_since=wakes_since,
            now=datetime(2026, 12, 3, 12, tzinfo=TZ),
            tz=TZ,
        )

    def test_totals_count_wakes_and_split_them(self):
        episodes = [
            episode(DEC1, 10, 2.0, wakes=3, wakes_integration=1,
                    wake_times=[DEC1 + 60, DEC1 + 3600, DEC1 + 7200]),
            episode(DEC1 + 11 * 3600, 10, 1.0, wakes=1,
                    wake_times=[DEC1 + 11 * 3600 + 60]),
        ]
        payload = self._payload(episodes)
        totals = payload["totals"]
        self.assertEqual(totals["wakes"], 4)
        self.assertEqual(totals["wakes_integration"], 1)
        self.assertEqual(totals["wakes_car"], 3)
        self.assertAlmostEqual(totals["wakes_per_day"], 4 / 20 * 24, places=2)
        self.assertAlmostEqual(totals["drain_kwh_per_wake"], 2.4 / 4, places=3)

    def test_drain_per_wake_is_scoped_to_the_watched_window(self):
        # 20 h park, wake tracking started 8 h before it ended: 60 % of the
        # drain belongs to the watched window, and one wake lands in it.
        episodes = [episode(DEC1, 20, 2.0, wakes=1, wake_times=[DEC1 + 19 * 3600])]
        payload = self._payload(episodes, wakes_since=DEC1 + 8 * 3600)
        totals = payload["totals"]
        self.assertAlmostEqual(totals["wakes_hours"], 12.0, places=1)
        self.assertAlmostEqual(totals["drain_kwh_tracked"], 0.96, places=2)
        self.assertAlmostEqual(totals["drain_kwh_per_wake"], 0.96, places=3)

    def test_drain_per_wake_is_withheld_until_the_window_is_long_enough(self):
        # The same park with only four watched hours: the association is shown
        # as a tracked total but not divided into a per-wake figure.
        episodes = [episode(DEC1, 20, 2.0, wakes=1, wake_times=[DEC1 + 19 * 3600])]
        payload = self._payload(episodes, wakes_since=DEC1 + 16 * 3600)
        totals = payload["totals"]
        self.assertAlmostEqual(totals["wakes_hours"], 4.0, places=1)
        self.assertAlmostEqual(totals["drain_kwh_tracked"], 0.32, places=2)
        self.assertIsNone(totals["drain_kwh_per_wake"])

    def test_wakes_are_bucketed_on_their_own_day(self):
        episodes = [
            episode(DEC1, 26, 3.0, wakes=2,
                    wake_times=[DEC1 + 3600, DEC1 + 25 * 3600]),
        ]
        payload = self._payload(episodes)
        days = {row["day"]: row for row in payload["daily"]}
        self.assertEqual(days["2026-12-01"]["wakes"], 1)
        self.assertEqual(days["2026-12-02"]["wakes"], 1)

    def test_the_rate_ignores_parks_that_predate_wake_recording(self):
        since = DEC1 + 30 * 3600
        episodes = [
            episode(DEC1, 20, 4.0),
            episode(DEC1 + 30 * 3600, 20, 1.0, wakes=2,
                    wake_times=[DEC1 + 30 * 3600 + 60, DEC1 + 45 * 3600]),
        ]
        payload = analytics.parked_drain(
            vin=VIN, name=None, usable_kwh=CAPACITY, episodes=episodes,
            last_sample=None, rate=None, currency="AUD",
            first_day="2026-12-01", last_day="2026-12-03",
            signals_since=DEC1, wakes_since=since,
            now=datetime(2026, 12, 3, 12, tzinfo=TZ), tz=TZ,
        )
        self.assertEqual(payload["totals"]["wakes"], 2)
        self.assertAlmostEqual(payload["totals"]["wakes_hours"], 20.0, places=1)
        self.assertAlmostEqual(payload["totals"]["wakes_per_day"], 2.4, places=2)

    def test_a_rate_needs_most_of_a_day_of_watched_park_time(self):
        payload = analytics.parked_drain(
            vin=VIN, name=None, usable_kwh=CAPACITY,
            episodes=[episode(DEC1, 5, 1.0, wakes=1, wake_times=[DEC1 + 60])],
            last_sample=None, rate=None, currency="AUD",
            first_day="2026-12-01", last_day="2026-12-02",
            signals_since=DEC1, wakes_since=DEC1,
            now=datetime(2026, 12, 2, 12, tzinfo=TZ), tz=TZ,
        )
        self.assertEqual(payload["totals"]["wakes"], 1)
        self.assertIsNone(payload["totals"]["wakes_per_day"])

    def test_wake_note_says_so_when_none_are_recorded(self):
        payload = self._payload([episode(DEC1, 8, 1.0)])
        self.assertIn("No wake-up recorded", payload["wake_note"])
        self.assertEqual(payload["wake_tracking"]["since"], DEC1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
