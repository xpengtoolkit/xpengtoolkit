#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Three ways a stale state is supposed to notice itself, and now does.

All three came out of the 2026-11-25..29 reports:

* **#35** - a P7+ whose `instant.drive` block froze at P while the car was
  driven home. The odometer kept climbing, the CADENCE stayed "parked", and the
  hourly passive query could not repair the sections the pushes had stopped
  carrying. The odometer moving is the evidence the parked verdict misses.
* **#34** - on 0.6.51 the fallback was finally polled, and its widget came back
  *behind* what Home Assistant held (14 488 km against 15 158). The replay guard
  refuses it, which leaves the fallback with nothing to do; only the car can
  refill the state, so that observation has to count as a reason to wake.
* **#36** - a freshly onboarded G6 restored a ten-day-old cache. Both client
  clocks start at "now", so `seconds_since_data` read 480 s and the watchdog's
  30-minute patience started over, for an entry that had never been contacted.

    python3 tests/test_stale_recovery.py
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib
import importlib.util
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402
import test_command_state_merge as _csm  # noqa: E402
import test_energy_guard as _eg  # noqa: E402
import test_mqtt_state_delivery as _delivery  # noqa: E402

_component.assert_is_default_target()

coordinator = _csm.coordinator
drive_evidence = importlib.import_module("custom_components.xpeng.drive_evidence")
poll_status = importlib.import_module("custom_components.xpeng.poll_status")

VIN = "L1NNSGHA3SB123456"


def _state(*, odometer=15158, drive=None, soc=50, charge=None):
    instant = {
        "odometer": {"total_mileage": odometer},
        "charge": dict(charge or {"battery_soc": soc}),
    }
    if drive is not None:
        instant["drive"] = drive
    return {"msg_content": {"instant": instant}, "vin": VIN}


class TheOdometerCountsAsMovement(unittest.TestCase):
    """Issue #35: the parked verdict reads a block that can stop arriving."""

    def _coord(self, held):
        coord = _eg._coordinator_with(held)
        coord.door_data_timestamp = None
        return coord

    def test_either_side_unknown_is_not_evidence(self):
        self.assertFalse(drive_evidence.odometer_advanced(None, _state(odometer=10)))
        self.assertFalse(drive_evidence.odometer_advanced(_state(odometer=10), None))
        self.assertFalse(
            drive_evidence.odometer_advanced(
                {"msg_content": {"instant": {}}}, _state(odometer=10)
            )
        )

    def test_a_real_advance_is_evidence(self):
        self.assertTrue(
            drive_evidence.odometer_advanced(
                _state(odometer=496), _state(odometer=497)
            )
        )

    def test_a_standing_reading_is_not(self):
        self.assertFalse(
            drive_evidence.odometer_advanced(
                _state(odometer=496), _state(odometer=496)
            )
        )
        self.assertFalse(
            drive_evidence.odometer_advanced(
                _state(odometer=496), _state(odometer=495)
            )
        )

    def test_an_advance_while_the_drive_block_says_p_is_still_movement(self):
        """The reported shape: shift_state P, odometer climbing."""
        held = _state(odometer=496, drive={"shift_state": 4, "speed": 0})
        coord = self._coord(held)
        moved = _state(odometer=501, drive={"shift_state": 4, "speed": 0})
        self.assertTrue(coord.set_vehicle_data(moved))
        self.assertTrue(coord.motion_evidence_recent())
        # The verdict itself is untouched on purpose: the energy guards keyed on
        # "parked" must not be rewritten by a cadence fix.
        self.assertIs(coord.vehicle_parked, True)

    def test_the_evidence_expires(self):
        coord = self._coord(_state(odometer=496))
        coord.set_vehicle_data(_state(odometer=501))
        # Both clocks are stamped together by set_vehicle_data; a cadence that
        # read only one of them would keep calling the car "moving" on the other.
        expiry = 2 * 60 * 60
        coord.last_odometer_advance_at -= expiry
        coord.last_motion_at -= expiry
        self.assertFalse(coord.motion_evidence_recent())


class TheCadenceTakesTheThirdSignal(unittest.TestCase):
    def test_motion_makes_a_parked_verdict_active(self):
        self.assertTrue(poll_status.is_active(True, False, True))
        self.assertFalse(poll_status.is_active(True, False, False))
        # No data is still not "moving", whatever else is true.
        self.assertFalse(poll_status.is_active(None, False, False))

    def test_the_interval_follows(self):
        active = poll_status.query_interval_seconds(
            True, False, scan_interval=60, parked_scan_interval=3600,
            motion_evidence=True,
        )
        parked = poll_status.query_interval_seconds(
            True, False, scan_interval=60, parked_scan_interval=3600,
        )
        self.assertEqual(active, 60)
        self.assertEqual(parked, 3600)


class TheWidgetBehindTheHeldStateIsEvidence(unittest.TestCase):
    """Issue #34: the fallback cannot merge a snapshot older than what we hold."""

    def _coord(self):
        coord = _eg._coordinator_with(_state(odometer=15158))
        coord.last_energy_data_timestamp = datetime.now(timezone.utc) - timedelta(hours=1)
        coord.last_data_timestamp = datetime.now(timezone.utc) - timedelta(hours=1)
        # What a real coordinator holds: the highest odometer ever accepted is
        # the floor a replay is judged against.
        coord.max_odometer = 15158
        return coord

    def test_a_replaying_widget_is_recorded(self):
        coord = self._coord()
        coord._merge_widget_state_if_mqtt_stale(
            {"odometer": {"total_mileage": 14488}, "charge": {"battery_soc": 90}}
        )
        self.assertGreater(coord.last_widget_behind_at, 0.0)
        # And nothing was merged: the held value is the newer one.
        self.assertEqual(
            coord._last_full_data["msg_content"]["instant"]["odometer"][
                "total_mileage"
            ],
            15158,
        )

    def test_a_usable_widget_clears_the_evidence(self):
        coord = self._coord()
        coord.last_widget_behind_at = 1234.0
        coord._merge_widget_state_if_mqtt_stale(
            {"odometer": {"total_mileage": 15160}, "charge": {"battery_soc": 49}}
        )
        self.assertEqual(coord.last_widget_behind_at, 0.0)
        self.assertEqual(
            coord._last_full_data["msg_content"]["instant"]["charge"]["battery_soc"],
            49,
        )


class TheEnergyAgeIsItsOwnClock(unittest.TestCase):
    """Issue #34's Q4: "when was the battery last measured" is not "when did MQTT
    last speak". A replayed snapshot answers the second and not the first."""

    def test_nothing_measured_yet_is_unknown(self):
        coord = _eg._coordinator_with(None)
        self.assertIsNone(coord.energy_data_age_seconds())

    def test_the_age_counts_from_the_last_changed_energy_value(self):
        coord = _eg._coordinator_with(None)
        coord.set_vehicle_data({**_eg._state(60), "has_fresh_energy_data": True})
        self.assertLess(coord.energy_data_age_seconds(), 5)
        coord.last_energy_data_timestamp = datetime.now(timezone.utc) - timedelta(
            hours=3
        )
        self.assertAlmostEqual(coord.energy_data_age_seconds(), 3 * 3600, delta=5)

    def test_a_replayed_snapshot_does_not_reset_it(self):
        """The clock only moves when the values move (0.6.52's rule)."""
        coord = _eg._coordinator_with(None)
        frame = {**_eg._state(60), "has_fresh_energy_data": True}
        coord.set_vehicle_data(frame)
        coord.last_energy_data_timestamp -= timedelta(hours=2)
        coord.set_vehicle_data({**_eg._state(60), "has_fresh_energy_data": True})
        self.assertGreater(coord.energy_data_age_seconds(), 7000)

    def test_the_polling_status_exposes_it(self):
        sensor = (_component.component_dir() / "sensor.py").read_text(encoding="utf-8")
        self.assertIn('"energy_data_age_seconds"', sensor)
        self.assertIn("energy_data_age_seconds", (
            _component.component_dir() / "coordinator.py"
        ).read_text(encoding="utf-8"))


class TheDataClockCanStartFromTheCache(unittest.TestCase):
    """Issue #36: a restored state is not "we have just started"."""

    def test_seeding_moves_the_clock_back_to_the_cache(self):
        client, _calls = _delivery._client()
        restored = datetime.now(timezone.utc) - timedelta(days=10)
        client.seed_meaningful_state_clock(restored.timestamp())
        self.assertEqual(client.last_meaningful_state_ts, restored.timestamp())

    def test_it_never_moves_the_clock_forward(self):
        client, _calls = _delivery._client()
        before = client.last_meaningful_state_ts
        client.seed_meaningful_state_clock(before + 3600)
        self.assertEqual(client.last_meaningful_state_ts, before)

    def test_none_is_ignored(self):
        client, _calls = _delivery._client()
        before = client.last_meaningful_state_ts
        client.seed_meaningful_state_clock(None)
        self.assertEqual(client.last_meaningful_state_ts, before)

    def test_the_setup_seeds_only_an_ancient_cache(self):
        """Pinned at the call site: a fresh cache (a reload) must not be seeded."""
        source = (_component.component_dir() / "__init__.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("mqtt_client.seed_meaningful_state_clock(", source)
        start = source.index("if coordinator.state_is_restored")
        block = source[start : source.index("seed_meaningful_state_clock(", start)]
        self.assertIn("restored_age", block)
        self.assertIn("ESCALATE_BACKOFF_SECONDS", block)


class TheStatusSaysWhenItIsACache(unittest.TestCase):
    def test_the_polling_status_reports_a_restored_state(self):
        source = (_component.component_dir() / "sensor.py").read_text(encoding="utf-8")
        self.assertIn('"state_restored"', source)
        self.assertIn("state_is_restored", source)


class TheWidgetsNullsAreNotReadings(unittest.TestCase):
    """A null in the REST widget is "not reported" and must not erase a reading.

    Measured 2026-12-10 on a parked G6: the widget answers
    ``{"charge": {"battery_soc": 34, "battery_keep_warm_status": null}, "hvac":
    {...}, "protectMode": {...}}``. Merged as-is, the nulls replaced the values
    the push stream had left, and the climate entity, Pet mode and Battery
    preheating read "unknown" a few minutes after every wake.
    """

    def _coord(self):
        state = _state(odometer=15158, charge={
            "battery_soc": 35, "battery_keep_warm_status": 0,
        })
        instant = state["msg_content"]["instant"]
        instant["hvac"] = {"hvac_on": 0, "hvac_temp_float": 22.0}
        instant["protectMode"] = {"protect_mode_status": 0}
        coord = _eg._coordinator_with(state)
        coord.last_energy_data_timestamp = datetime.now(timezone.utc) - timedelta(hours=1)
        coord.last_data_timestamp = datetime.now(timezone.utc) - timedelta(hours=1)
        coord.max_odometer = 15158
        return coord

    def test_nulls_keep_the_held_values(self):
        coord = self._coord()
        coord._merge_widget_state_if_mqtt_stale({
            "odometer": {"total_mileage": 15160},
            "charge": {"battery_soc": 34, "battery_keep_warm_status": None},
            "hvac": {"hvac_on": None, "hvac_quick_warm_mode": 0},
            "protectMode": {"protect_mode_status": None},
        })
        instant = coord._last_full_data["msg_content"]["instant"]
        # The real values in the widget still win...
        self.assertEqual(instant["charge"]["battery_soc"], 34)
        self.assertEqual(instant["hvac"]["hvac_quick_warm_mode"], 0)
        # ...and its nulls leave the held readings alone.
        self.assertEqual(instant["charge"]["battery_keep_warm_status"], 0)
        self.assertEqual(instant["hvac"]["hvac_on"], 0)
        self.assertEqual(instant["hvac"]["hvac_temp_float"], 22.0)
        self.assertEqual(instant["protectMode"]["protect_mode_status"], 0)

    def test_an_all_null_section_is_not_merged(self):
        coord = self._coord()
        coord._merge_widget_state_if_mqtt_stale({
            "odometer": {"total_mileage": 15160},
            "protectMode": {"protect_mode_status": None},
        })
        instant = coord._last_full_data["msg_content"]["instant"]
        self.assertEqual(instant["protectMode"], {"protect_mode_status": 0})


if __name__ == "__main__":
    unittest.main(verbosity=2)
