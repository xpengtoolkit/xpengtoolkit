#!/usr/bin/env python3
"""Turns real telemetry shapes into samples, trips, charges and days.

    python3 tests/test_cardata_derive.py

The fixtures are shaped like the two payloads the integration actually sees:
the MQTT ``msg_content`` snapshot (nested ``instant``/``interval``) and the REST
widget (same sections at the top level). Every rule asserted here is one the UI
depends on, not an implementation detail.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest
from datetime import timezone, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


derive = _load("xpengtest.cardata_derive", PKG / "cardata_derive.py")

VIN = "L1NNSGHA0SB000000"


def mqtt_frame(
    *,
    soc=64,
    odometer=12000.0,
    speed=0.0,
    power=0.0,
    lat=None,
    lon=None,
    charging_state=0,
    shift=3,
    mode=0,
):
    return {
        "vin": VIN,
        "msg_content": {
            "instant": {
                "charge": {
                    "battery_soc": soc,
                    "charging_state": charging_state,
                    "charge_gun_status": 0,
                },
                "drive": {"shift_state": shift},
                "odometer": {
                    "total_mileage": odometer,
                    "avalible_driving_distance": 300.0,
                },
                "ext": {"vehicleMode": mode},
                "hvac": {"hvac_inner_temp_float": 22.5},
                "tpms": {
                    "tpms_pressure_fl": 250.0,
                    "tpms_pressure_fr": 251.0,
                    "tpms_pressure_rl": 252.0,
                    "tpms_pressure_rr": 253.0,
                },
            },
            "interval": {
                "drive": {"speed": speed, "latitude": lat, "longitude": lon, "angle": 90.0},
                "charge": {"power": power},
            },
        },
    }


class NormalizeTest(unittest.TestCase):
    def test_mqtt_snapshot_maps_every_recorded_field(self):
        row = derive.normalize_sample(
            mqtt_frame(soc=64, odometer=12000.5, speed=48.0, lat=-33.8, lon=151.2),
            vin=VIN, ts=1000, source="mqtt",
        )
        self.assertEqual(row["soc"], 64)
        self.assertEqual(row["odometer_km"], 12000.5)
        self.assertEqual(row["speed_kmh"], 48.0)
        self.assertEqual((row["lat"], row["lon"]), (-33.8, 151.2))
        self.assertEqual(row["shift"], "P")
        self.assertEqual(row["cabin_c"], 22.5)
        self.assertEqual(row["tyre_fl"], 250.0)
        self.assertEqual(row["source"], "mqtt")
        self.assertFalse(row["charging"])

    def test_rest_widget_shape_is_understood_without_instant(self):
        widget = {
            "charge": {"battery_soc": 71, "slow_charge_port_status": 2},
            "odometer": {"total_mileage": 67237, "avalible_driving_distance": 374},
            "ext": {"vehicleMode": 0},
        }
        row = derive.normalize_sample(widget, vin=VIN, ts=2000, source="rest")
        self.assertEqual(row["soc"], 71)
        self.assertEqual(row["odometer_km"], 67237)
        self.assertEqual(row["range_km"], 374)
        self.assertTrue(row["plugged"])
        self.assertIsNone(row["speed_kmh"], "the widget carries no speed")

    def test_charging_is_the_state_code_or_real_power(self):
        self.assertTrue(derive.normalize_sample(
            mqtt_frame(charging_state=2), vin=VIN, ts=1)["charging"])
        self.assertTrue(derive.normalize_sample(
            mqtt_frame(power=7.4), vin=VIN, ts=1)["charging"])
        self.assertFalse(derive.normalize_sample(
            mqtt_frame(charging_state=1, power=0.0), vin=VIN, ts=1)["charging"])

    def test_sentinels_and_impossible_values_become_none(self):
        row = derive.normalize_sample(
            mqtt_frame(soc=255, speed=255.0, odometer=None), vin=VIN, ts=1)
        self.assertIsNone(row["soc"])
        self.assertIsNone(row["speed_kmh"])

    def test_issue_79_inherited_charger_power_is_not_current_charging(self):
        def state(mileage, power, charging_state):
            return {"msg_content": {
                "instant": {
                    "charge": {"charging_state": charging_state, "battery_soc": 90,
                               "charge_gun_status": 0, "charge_connector_status": 0},
                    "odometer": {"total_mileage": mileage},
                },
                "interval": {"charge": {"power": power}},
            }}

        def row(mileage, power, status, ts):
            return derive.normalize_sample(
                state(mileage, power, status), vin="SYNTHETIC",
                ts=ts, source="rest", drive_fresh=False,
            )

        stale = row(100, 10, 0, 1000)
        next_row = row(105, 0, 0, 1300)
        clean = row(100, 0, 0, 1000)
        self.assertIsNone(stale["power_kw"])
        self.assertEqual(stale["charging"], 0)
        self.assertEqual(stale["plugged"], 0)
        self.assertTrue(derive.odometer_advanced(stale, next_row))
        self.assertTrue(derive.odometer_advanced(clean, next_row))

    def test_issue_79_explicit_charging_and_fresh_power_still_count(self):
        explicit = derive.normalize_sample(
            mqtt_frame(charging_state=2, power=0.0), vin=VIN, ts=1,
            drive_fresh=False,
        )
        self.assertEqual(explicit["charging"], 1)
        self.assertEqual(explicit["plugged"], 1)
        self.assertIsNone(explicit["power_kw"])
        fresh = derive.normalize_sample(
            mqtt_frame(charging_state=0, power=7.0), vin=VIN, ts=1,
        )
        self.assertEqual(fresh["charging"], 1)
        self.assertEqual(fresh["plugged"], 1)
        self.assertEqual(fresh["power_kw"], 7.0)

    def test_issue_79_a_frame_that_says_nothing_leaves_state_unknown(self):
        row = derive.normalize_sample(
            {"msg_content": {"instant": {"odometer": {"total_mileage": 1}}}},
            vin=VIN, ts=1, drive_fresh=False,
        )
        self.assertIsNone(row["charging"])
        self.assertIsNone(row["plugged"])

    def test_null_island_is_not_a_position(self):
        row = derive.normalize_sample(mqtt_frame(lat=0, lon=0), vin=VIN, ts=1)
        self.assertIsNone(row["lat"])
        self.assertIsNone(row["lon"])

    def test_a_frame_with_no_readings_is_not_a_sample(self):
        empty = {"msg_content": {"instant": {}, "interval": {}}}
        self.assertIsNone(derive.normalize_sample(empty, vin=VIN, ts=1))

    def test_charge_statistics_are_recorded(self):
        frame = mqtt_frame(soc=77)
        frame["msg_content"]["instant"]["chargeStatistics"] = {
            "usageElectricity": 20.1,
            "addedRange": 134,
            "chargeTime": 1241000,
        }
        row = derive.normalize_sample(frame, vin=VIN, ts=1)
        self.assertEqual(row["charge_usage_kwh"], 20.1)
        self.assertEqual(row["charge_added_range_km"], 134)
        self.assertEqual(row["charge_time_ms"], 1241000)

    def test_vehicle_mode_is_the_shift_fallback(self):
        row = derive.normalize_sample(
            mqtt_frame(shift=99, mode=2), vin=VIN, ts=1)
        self.assertEqual(row["shift"], "D")


class ThrottleTest(unittest.TestCase):
    def _sample(self, ts, **kwargs):
        return derive.normalize_sample(mqtt_frame(**kwargs), vin=VIN, ts=ts)

    def test_first_sample_always_stored(self):
        self.assertTrue(derive.should_store(None, self._sample(100), None))

    def test_parked_rows_are_spaced_fifteen_minutes(self):
        previous = self._sample(100)
        self.assertFalse(derive.should_store(previous, self._sample(200), 100))
        self.assertTrue(derive.should_store(previous, self._sample(1000), 100))

    def test_charging_rows_are_one_per_minute(self):
        previous = self._sample(100, charging_state=2, power=7.0)
        current = self._sample(130, charging_state=2, power=7.0)
        self.assertFalse(derive.should_store(previous, current, 100))
        self.assertTrue(derive.should_store(previous, self._sample(160, charging_state=2, power=7.0), 100))

    def test_activity_change_is_always_stored(self):
        parked = self._sample(100)
        charging = self._sample(105, charging_state=2, power=7.0)
        self.assertTrue(derive.should_store(parked, charging, 100))

    def test_a_soc_step_is_stored_even_when_parked(self):
        previous = self._sample(100, soc=50)
        self.assertTrue(derive.should_store(previous, self._sample(200, soc=52), 100))

    def test_a_completed_charge_statistics_frame_is_stored(self):
        previous = self._sample(100)
        current = self._sample(110)
        current["charge_usage_kwh"] = 20.1
        current["charge_added_range_km"] = 134
        self.assertTrue(derive.should_store(previous, current, 100))

    def test_driving_rows_are_thirty_seconds_apart(self):
        previous = self._sample(100, speed=50.0, shift=1)
        self.assertFalse(derive.should_store(previous, self._sample(110, speed=50.0, shift=1), 100))
        self.assertTrue(derive.should_store(previous, self._sample(140, speed=50.0, shift=1), 100))


def moving(ts, *, odo, soc, speed=45.0, lat=-33.8, lon=151.2):
    return {
        "vin": VIN, "ts": ts, "soc": soc, "range_km": None, "odometer_km": odo,
        "speed_kmh": speed, "power_kw": 0.0, "lat": lat, "lon": lon,
        "heading": None, "charging": 0, "plugged": 0, "shift": "D",
        "cabin_c": None, "outside_c": None, "tyre_fl": None, "tyre_fr": None,
        "tyre_rl": None, "tyre_rr": None, "source": "mqtt",
    }


def parked(ts, *, odo, soc):
    return dict(moving(ts, odo=odo, soc=soc, speed=0.0), shift="P")


def charging(ts, *, soc, power, odo=12000.0):
    return dict(parked(ts, odo=odo, soc=soc), charging=1, power_kw=power, plugged=1)


class TripTest(unittest.TestCase):
    def test_a_drive_becomes_one_trip_with_odometer_distance(self):
        rows = [moving(0, odo=100.0, soc=80), moving(300, odo=103.0, soc=79),
                moving(600, odo=106.0, soc=78)]
        trips, tracks = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(len(trips), 1)
        trip = trips[0]
        self.assertEqual(trip["distance_km"], 6.0)
        self.assertEqual(trip["duration_s"], 600)
        self.assertEqual(trip["soc_start"], 80)
        self.assertEqual(trip["soc_end"], 78)
        self.assertAlmostEqual(trip["energy_kwh"], 1.6)
        self.assertEqual(len(tracks[trip["id"]]), 3)
        self.assertTrue(trip["id"].endswith(":0"))

    def test_a_red_light_does_not_split_the_drive(self):
        rows = [moving(0, odo=100.0, soc=80), moving(300, odo=103.0, soc=79),
                parked(320, odo=103.0, soc=79), moving(500, odo=106.0, soc=78),
                moving(800, odo=109.0, soc=77)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["distance_km"], 9.0)

    def test_a_long_gap_with_odometer_progress_stays_one_trip(self):
        # Issue #80: 17 km was driven across the 28-minute outage. Splitting
        # dropped that distance; it is one drive with the actual total.
        rows = [moving(0, odo=100.0, soc=80), moving(300, odo=103.0, soc=79),
                moving(2000, odo=120.0, soc=75), moving(2300, odo=123.0, soc=74)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["distance_km"], 23.0)

    def test_a_blip_is_not_a_trip(self):
        rows = [moving(0, odo=100.0, soc=80), moving(60, odo=100.1, soc=80)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(trips, [])

    def test_without_odometer_distance_falls_back_to_speed(self):
        # Issue #80: a speed-only trip is still possible, but only across
        # short intervals that were actually observed.
        rows = [dict(moving(ts, odo=None, soc=80 - ts / 600, speed=50.0))
                for ts in range(0, 3601, 60)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(len(trips), 1)
        self.assertAlmostEqual(trips[0]["distance_km"], 50.0, places=3)


class LongGapTripStartTest(unittest.TestCase):
    """Issue #54 (25 Dec): after a long data gap a trip starts where its odometer was last seen.

    Reported: a 145 km trip was timed from 13:01, the first sample after a
    49-minute gap, while its odometer came from 12:11:45 - 145 km in 38 minutes
    read as 225 km/h. The first sample after the gap carries the old reading.
    """

    def test_the_start_is_the_sample_before_the_gap(self):
        rows = [
            parked(0, odo=15911.0, soc=72),
            # 49 minutes with no sample; the first after the gap still says 15 911
            dict(parked(2960, odo=15911.0, soc=72), shift=None, speed_kmh=None),
            # two minutes later the odometer catches up: 76 km had been driven
            dict(parked(3080, odo=15987.0, soc=55), shift=None, speed_kmh=None),
            dict(parked(3600, odo=16010.0, soc=44), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        trip = trips[0]
        self.assertEqual(trip["started_at"], 0)
        self.assertEqual(trip["odometer_start"], 15911.0)
        # The gap is the movement time (76 km in 49 min), so the average is a
        # car's speed - not 145 km in 38 minutes.
        self.assertLess(trip["avg_speed_kmh"], 150)

    def test_an_overnight_park_is_not_pulled_back(self):
        rows = [
            parked(0, odo=15000.0, soc=80),
            dict(parked(43200, odo=15000.0, soc=80), shift=None, speed_kmh=None),
            dict(parked(43260, odo=15001.0, soc=80), shift=None, speed_kmh=None),
            dict(parked(43500, odo=15002.0, soc=80), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        # 1 km over 12 hours is not a drive hidden in the gap: the start stays
        # at the first sample after it.
        self.assertEqual(trips[0]["started_at"], 43200)

    def test_a_car_like_jump_across_the_gap_anchors_at_the_old_reading(self):
        # 49 km in 49 minutes (60 km/h) is a drive: the trip starts where the
        # odometer was last read (0), not at the sample that caught it up.
        rows = [
            parked(0, odo=15911.0, soc=72),
            dict(parked(2960, odo=15960.0, soc=60), shift=None, speed_kmh=None),
            dict(parked(3080, odo=15987.0, soc=55), shift=None, speed_kmh=None),
            dict(parked(3600, odo=16010.0, soc=44), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], 0)

    def test_the_anchor_does_not_reach_back_across_a_charge(self):
        # issue #54 (28 Dec): 13:39:51 16 057 km / 8 %; a charge to 88 % at
        # 13:57:53 (odometer unchanged); 13:59:53 16 060 km. The trip must not
        # start before the charge.
        rows = [
            dict(parked(0, odo=16057.0, soc=8), shift=None, speed_kmh=None),
            dict(parked(1080, odo=16057.0, soc=88), shift=None, speed_kmh=None),
            dict(parked(1200, odo=16060.0, soc=88), shift=None, speed_kmh=None),
            dict(parked(1800, odo=16062.0, soc=88), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], 1080)
        self.assertEqual(trips[0]["soc_start"], 88)

    def test_a_one_km_hop_between_two_parked_samples_is_a_trip(self):
        # issue #54 (28 Dec): 17:58:51 15 341 km -> 18:14:52 15 342 km, 16 minutes
        # apart, shift P the whole time. The odometer-change anchor is too old to
        # be car-like; the previous sample is the start (1 km in 16 min).
        rows = [
            dict(parked(0, odo=15340.0, soc=46), shift=None, speed_kmh=None),
            dict(parked(3000, odo=15341.0, soc=46), shift=None, speed_kmh=None),
            dict(parked(3960, odo=15341.0, soc=45), shift=None, speed_kmh=None),
            dict(parked(4920, odo=15342.0, soc=45), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], 3960)
        self.assertEqual(trips[0]["distance_km"], 1.0)

    def test_an_impossibly_fast_odometer_jump_is_not_anchored(self):
        # 1 049 km in 49 minutes is no car: the trip starts at the sample that
        # first reports the new odometer, not at the reading before it.
        rows = [
            parked(0, odo=15911.0, soc=72),
            dict(parked(2960, odo=16960.0, soc=60), shift=None, speed_kmh=None),
            dict(parked(3080, odo=16987.0, soc=55), shift=None, speed_kmh=None),
            dict(parked(3600, odo=17010.0, soc=44), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], 2960)

    def test_a_sample_after_the_gap_does_not_move_the_anchor(self):
        # issue #54 (27 Dec): the store has a sample ~12:59 (HA does not show
        # it) carrying the old reading; the anchor is still where the odometer
        # last changed (12:11:45), not the last sample before the advance.
        rows = [
            parked(0, odo=15911.0, soc=72),
            dict(parked(2400, odo=15911.0, soc=72), shift=None, speed_kmh=None),
            dict(parked(2880, odo=15911.0, soc=72), shift=None, speed_kmh=None),
            dict(parked(3080, odo=15987.0, soc=55), shift=None, speed_kmh=None),
            dict(parked(3600, odo=16010.0, soc=44), shift=None, speed_kmh=None),
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], 0)


class ChargeTypeInferenceTest(unittest.TestCase):
    """Issue #54 (25 Dec): with no power reported, the average decides DC or AC."""

    @staticmethod
    def _charge_rows(*, socrates, step_s):
        return [
            dict(parked(i * step_s, odo=15000.0, soc=soc), shift=None,
                 speed_kmh=None, power_kw=None)
            for i, soc in enumerate(socrates)
        ]

    def test_a_fast_rest_only_charge_is_dc(self):
        # 32 -> 100 % in 14 minutes on an 80 kWh pack: 54.4 kWh, ~233 kW average.
        rows = self._charge_rows(
            socrates=[32, 42, 52, 62, 72, 82, 92, 100], step_s=120,
        )
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(len(charges), 1)
        charge = charges[0]
        self.assertIsNone(charge["peak_power_kw"])
        self.assertEqual(charge["is_dc"], 1)

    def test_a_slow_rest_only_charge_is_ac(self):
        rows = self._charge_rows(
            socrates=[40, 41, 42, 43, 44, 45, 46], step_s=600,
        )
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(len(charges), 1)
        charge = charges[0]
        self.assertIsNone(charge["peak_power_kw"])
        self.assertEqual(charge["is_dc"], 0)

    def test_a_reported_peak_still_decides_when_there_is_one(self):
        rows = self._charge_rows(socrates=[40, 50, 60], step_s=600)
        for row in rows:
            row["power_kw"] = 11.0
            row["charging"] = 1
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["peak_power_kw"], 11.0)
        self.assertEqual(charges[0]["is_dc"], 0)


class RestMergeStaleDriveTest(unittest.TestCase):
    """Issue #54: a REST merge must not pass on the drive block it inherited.

    Reported 2026-12-21: two drives of 20 Dec, 12:42-14:08 and 23:11-00:23,
    became one trip of "11h 45m moving". A REST widget merge overlays the
    widget's sections onto the last pushed state, so speed and gear in it are
    whatever the car said before the push stream went quiet - a stale D turned
    a parked afternoon into one continuous drive. A partial frame without its
    own drive block has nothing to say about them either.
    """

    def test_a_rest_merge_clears_the_drive_fields_it_inherited(self):
        row = derive.normalize_sample(
            mqtt_frame(odometer=14784.0, speed=40.0, shift=1, power=7.0),
            vin=VIN, ts=1, drive_fresh=False,
        )
        for key in ("speed_kmh", "shift", "lat", "lon", "heading", "power_kw"):
            self.assertIsNone(row[key], key)
        self.assertEqual(row["odometer_km"], 14784.0)
        # A frame that carried its own drive block keeps them.
        fresh = derive.normalize_sample(
            mqtt_frame(odometer=14784.0, speed=40.0, shift=1, power=7.0),
            vin=VIN, ts=1,
        )
        self.assertEqual(fresh["speed_kmh"], 40.0)
        self.assertEqual(fresh["shift"], "D")

    def test_a_stale_gear_cannot_merge_two_drives(self):
        def drive(first_ts, first_odo):
            return [
                derive.normalize_sample(
                    mqtt_frame(odometer=first_odo + i * 0.4, speed=40.0, shift=1),
                    vin=VIN, ts=first_ts + i * 30,
                )
                for i in range(11)
            ]

        first = drive(0, 100.0)        # 0..300
        second = drive(8000, 104.0)    # 8000..8300
        stale_state = mqtt_frame(odometer=104.0, speed=40.0, shift=1)

        gap_fresh = [
            derive.normalize_sample(
                stale_state, vin=VIN, ts=420 + i * 120, drive_fresh=False,
            )
            for i in range(63)         # 420..7860, every 2 minutes
        ]
        trips, _ = derive.segment_trips(first + gap_fresh + second)
        self.assertEqual([trip["started_at"] for trip in trips], [0, 8000])
        self.assertEqual(trips[0]["ended_at"], 300)

        # Even when the samples still carry the stale D/speed (what the
        # 0.7.20/0.7.21 recorder wrote), the movement guard splits the run:
        # 45 minutes without the odometer advancing is a stale drive block.
        gap_stale = [
            derive.normalize_sample(stale_state, vin=VIN, ts=420 + i * 120)
            for i in range(63)
        ]
        merged, _ = derive.segment_trips(first + gap_stale + second)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["ended_at"], 300)

    def test_a_stale_gear_stretch_is_cut_at_the_last_odometer_change(self):
        rows = [
            derive.normalize_sample(
                mqtt_frame(odometer=100.0 + i * 0.4, speed=40.0, shift=1),
                vin=VIN, ts=i * 30,
            )
            for i in range(11)                      # 0..300, 100 -> 104 km
        ]
        # The stale "D"/speed block that 0.7.20 wrote while the car was parked.
        stale = mqtt_frame(odometer=104.0, speed=40.0, shift=1)
        rows += [
            derive.normalize_sample(stale, vin=VIN, ts=420 + i * 120)
            for i in range(180)                     # six hours
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["ended_at"], 300)
        self.assertEqual(trips[0]["distance_km"], 4.0)

    def test_a_stale_gear_block_with_no_odometer_progress_is_not_a_trip(self):
        stale = mqtt_frame(odometer=104.0, speed=40.0, shift=1)
        rows = [
            derive.normalize_sample(stale, vin=VIN, ts=i * 120)
            for i in range(60)                      # two hours, no odometer step
        ]
        self.assertEqual(derive.segment_trips(rows)[0], [])

    def test_a_drive_after_a_stale_block_starts_when_the_odometer_moves(self):
        stale = mqtt_frame(odometer=104.0, speed=40.0, shift=1)
        rows = [
            derive.normalize_sample(stale, vin=VIN, ts=i * 120)
            for i in range(60)                      # 0..7080, stale block
        ]
        rows += [
            derive.normalize_sample(
                mqtt_frame(odometer=104.4 + i * 0.4, speed=40.0, shift=1),
                vin=VIN, ts=7200 + i * 30,
            )
            for i in range(6)                       # 7200..7350
        ]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], 7200)


class PolledDriveTest(unittest.TestCase):
    """Issue #48: a drive seen only through REST polling is still a trip.

    Reported 2026-12-15 on a G6: the odometer went 14 784 -> 15 092 km (308 km)
    while the panel showed 91 km in three trips. The missing 217 km were exactly
    the stretches where the odometer advanced in ~5-minute steps with speed 0
    and the gear at P - everything ``is_moving`` reads said parked. The
    odometer evidence is the same one the integration already trusts for the
    watchdog; it is now what starts and continues a trip.
    """

    def test_a_polled_drive_becomes_a_trip_with_odometer_distance(self):
        rows = [
            parked(0, odo=14784.0, soc=80),
            parked(300, odo=14789.0, soc=79),
            parked(600, odo=14795.0, soc=78),
            parked(900, odo=14801.0, soc=77),
        ]
        trips, tracks = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(len(trips), 1)
        trip = trips[0]
        self.assertEqual(trip["distance_km"], 17.0)
        self.assertEqual(trip["started_at"], 0)
        self.assertEqual(trip["ended_at"], 900)
        self.assertEqual(trip["soc_start"], 80)
        self.assertEqual(trip["soc_end"], 77)
        self.assertEqual(trip["moving_s"], 900)
        self.assertIsNotNone(trip["avg_speed_kmh"])
        self.assertEqual(len(tracks[trip["id"]]), 4)

    def test_a_parked_car_does_not_become_a_trip(self):
        rows = [parked(0, odo=14784.0, soc=80), parked(300, odo=14784.0, soc=80),
                parked(600, odo=14784.0, soc=80)]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(trips, [])

    def test_an_odometer_that_went_backwards_is_not_a_drive(self):
        """A replayed older snapshot must not start or extend a trip."""
        rows = [parked(0, odo=14801.0, soc=80), parked(300, odo=14795.0, soc=80),
                parked(600, odo=14789.0, soc=80)]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(trips, [])

    def test_a_stop_inside_the_gap_does_not_split_the_drive(self):
        rows = [parked(0, odo=14784.0, soc=80), parked(300, odo=14789.0, soc=79),
                parked(400, odo=14789.0, soc=79), parked(700, odo=14795.0, soc=78)]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["distance_km"], 11.0)
        # The stopped sample is not part of the run, so the whole interval the
        # odometer step spans (300 -> 700) is attributed to moving time - the
        # same way the existing drive logic attributes a gap. The distance is
        # exact; only the average-speed denominator carries that small error.
        self.assertEqual(trips[0]["moving_s"], 700)

    def test_a_long_gap_between_polls_with_odometer_progress_stays_one_trip(self):
        # Issue #80: the 21 km between the 5-minute polls is real odometer
        # travel; the elapsed gap is not a reason to split it off and lose it.
        rows = [parked(0, odo=14784.0, soc=80), parked(300, odo=14789.0, soc=79),
                parked(3000, odo=14810.0, soc=76), parked(3300, odo=14815.0, soc=75)]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["distance_km"], 31.0)

    def test_a_charging_sample_is_never_a_drive(self):
        """A charge with a changed odometer stays a charge, not a trip."""
        rows = [parked(0, odo=14800.0, soc=41),
                charging(60, soc=42.0, power=7.0, odo=14805.0),
                charging(120, soc=43.0, power=7.0, odo=14810.0)]
        trips, _ = derive.segment_trips(rows)
        self.assertEqual(trips, [])
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(len(charges), 1)

    def test_a_speed_driven_trip_still_works_next_to_a_polled_one(self):
        # Issue #80: the polled 17 km across the outage belongs to the same
        # trip as the 3 + 5 km observed around it.
        rows = [moving(0, odo=100.0, soc=80), moving(300, odo=103.0, soc=79),
                parked(2000, odo=120.0, soc=75), parked(2300, odo=125.0, soc=74)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80.0)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["distance_km"], 25.0)


class ChargeTest(unittest.TestCase):
    def test_a_charge_uses_the_soc_estimate_and_flags_dc(self):
        rows = [charging(0, soc=40, power=25.0), charging(600, soc=50, power=24.0),
                charging(1200, soc=60, power=22.0), charging(1800, soc=80, power=20.0)]
        charges, curves = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(len(charges), 1)
        charge = charges[0]
        self.assertAlmostEqual(charge["energy_kwh"], 32.0)
        self.assertEqual(charge["soc_start"], 40)
        self.assertEqual(charge["soc_end"], 80)
        self.assertEqual(charge["is_dc"], 1)
        self.assertEqual(len(curves[charge["id"]]), 4)

    def test_an_ac_charge_is_not_dc(self):
        rows = [charging(0, soc=50, power=7.0), charging(600, soc=55, power=7.0),
                charging(1200, soc=60, power=7.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(charges[0]["is_dc"], 0)

    def test_a_charge_without_power_is_estimated(self):
        rows = [charging(0, soc=50, power=None), charging(600, soc=55, power=None),
                charging(1200, soc=60, power=None)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(charges[0]["estimated"], 1)

    def test_the_soc_estimate_is_the_energy_even_when_power_reads_higher(self):
        # issue #65: the Energy figure is energy into the pack; SoC x capacity is
        # the primary value, the power integral only a cross-check/fallback.
        rows = [charging(0, soc=50, power=60.0), charging(600, soc=55, power=60.0),
                charging(1200, soc=60, power=60.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 8.0)
        self.assertEqual(charges[0]["estimated"], 1)

    def test_agreeing_soc_and_power_are_not_flagged_estimated(self):
        rows = [charging(0, soc=40, power=16.0), charging(900, soc=45, power=16.0),
                charging(1800, soc=50, power=16.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 8.0)
        self.assertEqual(charges[0]["estimated"], 0)

    def test_power_is_the_fallback_when_the_soc_cannot_be_read(self):
        rows = [charging(0, soc=None, power=7.0), charging(600, soc=None, power=7.0),
                charging(1200, soc=None, power=7.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 7.0 * 1200 / 3600, places=3)
        self.assertEqual(charges[0]["estimated"], 1)

    def test_two_charges_on_either_side_of_a_day_are_separate(self):
        rows = [charging(0, soc=40, power=7.0), charging(600, soc=50, power=7.0),
                charging(20000, soc=30, power=7.0), charging(20600, soc=40, power=7.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(len(charges), 2)

    def test_a_trickle_is_not_a_session(self):
        rows = [charging(0, soc=50, power=7.0), charging(60, soc=50.1, power=7.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(charges, [])

    def test_issue_74_an_idle_sample_breaks_the_power_integral(self):
        # Issue #74 reproduction: the session stays whole, but the power
        # integral may not bridge the two idle observations and make the
        # SoC-derived energy look measured.
        base = 1700000000
        rows = [
            dict(ts=base + t, vin="SYNTHETIC", charging=flag, power_kw=p,
                 soc=soc, speed_kmh=0, shift="P", odometer_km=100)
            for t, flag, p, soc in [
                (0, True, 10, 30), (5, False, 0, 30),
                (899, False, 0, 30), (900, True, 10, 33),
            ]
        ]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80)
        self.assertEqual(len(charges), 1)
        charge = charges[0]
        self.assertEqual(charge["energy_kwh"], 2.4)
        self.assertEqual(charge["duration_s"], 900)
        self.assertEqual(charge["estimated"], 1)
        self.assertEqual(charge["power_coverage"], 0.0)
        self.assertIsNone(charge["power_kwh"])
        # The helper itself no longer bridges the idle rows either; endpoints
        # alone still integrate, which is why the session passes the whole
        # window (and reports the coverage).
        self.assertIsNone(derive._integrate_power(rows))
        self.assertEqual(derive._integrate_power([rows[0], rows[-1]]), 2.5)

    def test_issue_74_full_power_coverage_keeps_a_measured_agreement(self):
        rows = [charging(0, soc=40, power=16.0), charging(900, soc=45, power=16.0),
                charging(1800, soc=50, power=16.0)]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(charges[0]["estimated"], 0)
        self.assertEqual(charges[0]["power_coverage"], 1.0)
        self.assertEqual(charges[0]["power_kwh"], 8.0)


class ChargeCurveSpikeTest(unittest.TestCase):
    """Issue #87: a burst of 1 % SoC steps is not a 2,880 kW charge."""

    def test_a_one_second_soc_burst_is_smoothed_and_capped(self):
        rows = [
            charging(0, soc=20, power=400.0),
            charging(30, soc=21, power=400.0),
            charging(60, soc=22, power=400.0),
            charging(61, soc=23, power=None),
            charging(62, soc=24, power=None),
            charging(120, soc=25, power=400.0),
        ]
        charges, curves = derive.segment_charges(rows, capacity_kwh=80.0)
        curve = curves[charges[0]["id"]]
        values = [p["power_kw"] for p in curve if p["power_kw"] is not None]
        self.assertTrue(values)
        self.assertLessEqual(max(values), 400.0)
        # The two burst rows are not 1,440/2,880 kW; they are the 60 s rate.
        by_ts = {p["ts"] - rows[0]["ts"]: p["power_kw"] for p in curve}
        for ts in (61, 62):
            self.assertIsNotNone(by_ts[ts])
            self.assertLess(by_ts[ts], 400.0)
            self.assertGreater(by_ts[ts], 100.0)

    def test_a_rest_only_charge_uses_a_window_not_a_single_second_step(self):
        rows = [
            charging(0, soc=30, power=None),
            charging(5, soc=31, power=None),
            charging(6, soc=32, power=None),
            charging(60, soc=33, power=None),
            charging(120, soc=34, power=None),
            charging(180, soc=35, power=None),
        ]
        charges, curves = derive.segment_charges(rows, capacity_kwh=80.0)
        curve = curves[charges[0]["id"]]
        values = [p["power_kw"] for p in curve if p["power_kw"] is not None]
        self.assertTrue(values)
        # No measured peak exists here, but the 60 s window still prevents the
        # queued 1 % steps from becoming thousands of kW.
        self.assertLess(max(values), 300.0)
        # A point less than the window after the first observation has no
        # longer-window evidence and is not invented.
        by_ts = {p["ts"] - rows[0]["ts"]: p["power_kw"] for p in curve}
        self.assertIsNone(by_ts[5])
        self.assertIsNone(by_ts[6])


class CrossActivityTest(unittest.TestCase):
    """A charge must not absorb the drive after it, and a trip must not absorb the charge."""

    def test_a_drive_after_a_charge_is_not_part_of_the_charge(self):
        rows = [
            dict(charging(0, soc=75, power=98.0), range_km=396),
            dict(charging(60, soc=76, power=98.0), range_km=400),
            dict(charging(120, soc=77, power=98.0), range_km=406),
        ]
        rows += [
            dict(moving(400 + i * 60, odo=12000 + i * 2, soc=76 - i), range_km=400 - i * 8)
            for i in range(10)
        ]
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertEqual(len(charges), 1)
        charge = charges[0]
        self.assertEqual(charge["ended_at"], 120)
        self.assertEqual(charge["soc_start"], 75)
        self.assertEqual(charge["soc_end"], 77)
        self.assertEqual(charge["range_start_km"], 396)
        self.assertEqual(charge["range_end_km"], 406)
        self.assertGreater(charge["energy_kwh"], 0.3)

    def test_a_charge_after_a_trip_is_not_part_of_the_trip(self):
        rows = [moving(i * 60, odo=100 + i * 0.5, soc=60 - i * 0.5) for i in range(11)]
        rows += [charging(800 + i * 60, soc=45 + i * 2, power=7.0) for i in range(4)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=87.5)
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["ended_at"], 600)
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["started_at"], 800)

    def test_a_drive_splits_a_charge_into_two(self):
        rows = [
            charging(0, soc=40, power=7.0), charging(60, soc=42, power=7.0),
            moving(120, odo=100.0, soc=41),
            charging(180, soc=44, power=7.0), charging(240, soc=46, power=7.0),
        ]
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertEqual([c["soc_end"] - c["soc_start"] for c in charges], [2, 2])

    def test_a_parked_dip_inside_the_gap_does_not_split_a_charge(self):
        rows = [
            charging(0, soc=50, power=7.0), charging(60, soc=52, power=7.0),
            parked(90, odo=100.0, soc=52),
            charging(120, soc=54, power=7.0), charging(180, soc=56, power=7.0),
        ]
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["soc_start"], 50)
        self.assertEqual(charges[0]["soc_end"], 56)


class ChargeFromRiseTest(unittest.TestCase):
    """A charge seen over REST has rising SoC but no charge flag or power."""

    def _rows(self, *, stats=None):
        rows = [
            dict(parked(0, odo=100.0, soc=51), range_km=272),
            dict(parked(360, odo=100.0, soc=55), range_km=291),
            dict(parked(660, odo=100.0, soc=59), range_km=313),
            dict(parked(960, odo=100.0, soc=66), range_km=347),
            dict(parked(1260, odo=100.0, soc=75), range_km=396),
            dict(charging(1270, soc=75, power=98.4), range_km=396),
            dict(charging(1284, soc=76, power=98.4), range_km=400),
            dict(charging(1330, soc=77, power=0.0), range_km=406),
            dict(parked(5000, odo=100.0, soc=46), range_km=216),
        ]
        if stats is not None:
            rows.append(dict(parked(4000, odo=100.0, soc=46), range_km=216,
                             charge_usage_kwh=20.1, charge_added_range_km=stats))
        return rows

    def test_rising_soc_is_a_charge_with_the_baseline_as_its_start(self):
        charges, curves = derive.segment_charges(self._rows(), capacity_kwh=87.5)
        self.assertEqual(len(charges), 1)
        charge = charges[0]
        self.assertEqual(charge["started_at"], 0)
        self.assertEqual(charge["ended_at"], 1330)
        self.assertEqual(charge["soc_start"], 51)
        self.assertEqual(charge["soc_end"], 77)
        self.assertEqual(charge["range_start_km"], 272)
        self.assertEqual(charge["range_end_km"], 406)
        self.assertAlmostEqual(charge["energy_kwh"], 22.75, places=2)
        self.assertEqual(charge["peak_power_kw"], 98.4)
        self.assertGreater(len(curves[charge["id"]]), 4)
        self.assertTrue(
            any((p["power_kw"] or 0) > 10 for p in curves[charge["id"]]),
            "the curve should carry implied power for RIS samples",
        )

    def test_the_cars_added_range_energy_does_not_replace_the_soc_estimate(self):
        # issue #65: usageElectricity is addedRange x 0.15, not a measurement.
        # A block matching this session (range +134 km, 20.1 kWh) must not
        # override the SoC estimate of 51 -> 77 % on 87.5 kWh (22.75 kWh).
        charges, _ = derive.segment_charges(self._rows(stats=134), capacity_kwh=87.5)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 22.75, places=2)
        self.assertEqual(charges[0]["estimated"], 1)

    def test_statistics_from_another_charge_are_not_attached(self):
        charges, _ = derive.segment_charges(self._rows(stats=50), capacity_kwh=87.5)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 22.75, places=2)

    def test_statistics_with_a_very_different_duration_are_not_attached(self):
        # issue #54 (27 Dec): a 38 kWh figure showed on a 54 kWh DC charge; the
        # car's block had a matching added range, but its own duration said it
        # was a different (previous) charge.
        rows = self._rows(stats=134)
        for row in rows:
            if row.get("charge_usage_kwh") is not None:
                row["charge_time_ms"] = 2 * 3600 * 1000
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 22.75, places=2)

    def test_statistics_with_a_compatible_duration_are_still_not_the_energy(self):
        rows = self._rows(stats=134)
        for row in rows:
            if row.get("charge_usage_kwh") is not None:
                row["charge_time_ms"] = 1330 * 1000
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertAlmostEqual(charges[0]["energy_kwh"], 22.75, places=2)
        self.assertEqual(charges[0]["estimated"], 1)

    def test_the_cars_block_is_only_a_flagged_last_resort(self):
        # No SoC and no power: then, and only then, the car's usageElectricity
        # can give a value - and the row stays marked estimated.
        rows = [
            dict(charging(0, soc=None, power=None), range_km=100.0,
                 charge_usage_kwh=20.1, charge_added_range_km=134.0,
                 charge_time_ms=1200 * 1000),
            dict(charging(1200, soc=None, power=None), range_km=234.0,
                 charge_usage_kwh=20.1, charge_added_range_km=134.0,
                 charge_time_ms=1200 * 1000),
        ]
        charges, _ = derive.segment_charges(rows, capacity_kwh=87.5)
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["energy_kwh"], 20.1)
        self.assertEqual(charges[0]["estimated"], 1)

    def test_a_stale_statistics_block_is_rejected_by_the_tight_match(self):
        # issue #65: the 25 Dec 13:39 charge (range +303 km, 17.8 min) showed
        # the 10:45 block (+341 km, 15.2 min). The old max(8 km, 15 %) and
        # max(300 s, 25 %) tolerances both let it through.
        def block(**fields):
            row = dict(charging(1068, soc=None, power=None), range_km=1303.0,
                       charge_usage_kwh=51.15)
            row.update(fields)
            return [row]

        # A block from another charge by added range (341 vs 303 km).
        self.assertIsNone(derive._car_charge_energy(
            block(charge_added_range_km=341.0, charge_time_ms=1068 * 1000),
            started=0, ended=1068, range_gain=303.0,
        ))
        # Same range, but its chargeTime is 15.2 min on a 17.8 min session.
        self.assertIsNone(derive._car_charge_energy(
            block(charge_added_range_km=303.0, charge_time_ms=912 * 1000),
            started=0, ended=1068, range_gain=303.0,
        ))
        # A block that really matches both still attaches (as a last resort).
        self.assertEqual(derive._car_charge_energy(
            block(charge_added_range_km=303.0, charge_time_ms=1068 * 1000),
            started=0, ended=1068, range_gain=303.0,
        ), 51.15)

    def test_a_one_percent_blip_is_not_a_charge(self):
        # issue #54: SoC up 1 % and back within seconds - 0.8 kWh, "0 min",
        # no charging flag and no power. It must last a while to count.
        rows = [
            dict(parked(0, odo=100.0, soc=61), range_km=300),
            dict(parked(20, odo=100.0, soc=62), range_km=304),
            dict(parked(40, odo=100.0, soc=61), range_km=300),
        ]
        charges, _ = derive.segment_charges(rows, capacity_kwh=80.0)
        self.assertEqual(charges, [])


class DailyTest(unittest.TestCase):
    def test_days_are_local_not_utc(self):
        sydney = ZoneInfo("Australia/Sydney")
        # 2026-12-11T20:00Z is 07:00 on the 12th in Sydney.
        ts = 1797115200  # 2026-12-12T09:00Z? recomputed below
        ts = int(__import__("datetime").datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc).timestamp())
        trips = [{"started_at": ts, "distance_km": 12.0, "energy_kwh": 2.4}]
        rows = derive.daily_rows(trips, [], vin=VIN, tz=sydney)
        self.assertEqual(rows[0]["day"], "2026-12-12")
        self.assertEqual(rows[0]["distance_km"], 12.0)

    def test_a_day_with_both_a_trip_and_a_charge_has_one_row(self):
        utc = timezone.utc
        day = int(__import__("datetime").datetime(2026, 12, 12, 10, 0, tzinfo=utc).timestamp())
        trips = [{"started_at": day, "distance_km": 5.0, "energy_kwh": 1.0}]
        charges = [{"started_at": day, "energy_kwh": 20.0}]
        rows = derive.daily_rows(trips, charges, vin=VIN, tz=utc)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["charge_kwh"], 20.0)
        self.assertEqual(rows[0]["trips"], 1)
        self.assertEqual(rows[0]["charges"], 1)


class Issue80Test(unittest.TestCase):
    """Issue #80: speed fallback must not invent distance over sparse samples."""

    base = 1700000000

    def row(self, t, speed, shift, odo, soc):
        return dict(ts=self.base + t, vin="SYNTHETIC", charging=0,
                    speed_kmh=speed, shift=shift, odometer_km=odo, soc=soc)

    def test_unchanged_odometer_contradicts_a_speed_fallback(self):
        for gap in (90, 600):
            rows = [self.row(0, 60, "D", 100, 70),
                    self.row(gap, 60, "D", 100, 69)]
            self.assertEqual(derive.segment_trips(rows, capacity_kwh=80)[0], [],
                             gap)

    def test_an_explicit_stop_with_no_odometer_progress_is_not_a_trip(self):
        rows = [self.row(0, 60, "D", 100, 70), self.row(300, 0, "P", 100, 70),
                self.row(600, 60, "D", 100, 69)]
        self.assertEqual(derive.segment_trips(rows, capacity_kwh=80)[0], [])

    def test_real_odometer_progress_across_the_same_gap_is_kept(self):
        rows = [self.row(0, 60, "D", 100, 70),
                self.row(600, 60, "D", 110, 69)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80)
        self.assertEqual([(t["distance_km"], t["moving_s"]) for t in trips],
                         [(10.0, 600)])

    def test_a_sparse_speed_only_gap_is_not_integrated(self):
        rows = [self.row(0, 60, "D", None, 70),
                self.row(600, 60, "D", None, 69)]
        self.assertEqual(derive.segment_trips(rows, capacity_kwh=80)[0], [])

    def test_a_short_speed_only_interval_is_still_estimated_distance(self):
        rows = [self.row(0, 60, "D", None, 70),
                self.row(120, 60, "D", None, 69),
                self.row(240, 60, "D", None, 68)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80)
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["distance_km"], 4.0)
        self.assertEqual(trips[0]["moving_s"], 240)

    def test_an_explicit_stop_bounds_speed_only_moving_time(self):
        rows = [self.row(0, 60, "D", None, 70),
                self.row(60, 60, "D", None, 70),
                self.row(120, 0, "P", None, 70),
                self.row(180, 60, "D", None, 69),
                self.row(240, 60, "D", None, 69)]
        trips, _ = derive.segment_trips(rows, capacity_kwh=80)
        self.assertEqual(len(trips), 1)
        # Distance/time come only from the two short stretches that actually
        # have moving observations on both ends; the stop interval is not
        # credited to either.
        self.assertEqual(trips[0]["moving_s"], 120)
        self.assertEqual(trips[0]["distance_km"], 2.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
