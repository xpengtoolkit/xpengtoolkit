"""Step 2 of issue #51: the views, moved onto the activity module, are unchanged.

``vehicle_parked``, ``is_charging`` and ``motion_evidence_recent()`` now read
the motion evidence the activity tracker holds, and the gear through
``drive_evidence.read_gear``. This file shows they return what they returned
before (0.7.22), two ways:

* the gear: the old parked verdict and the old vehicle mode, copied here as
  they were, against the new ones over every kind of ``shift_state`` value;
* the replay sequences: each one is fed through a real coordinator
  (``set_vehicle_data``, the REST motion line, the charging hint) and through
  :class:`Views0722`, a frozen copy of the 0.7.22 coordinator's rules, and the
  views are compared after every step.

The copies below are frozen on purpose: they are the reference, not the code.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any
from unittest import mock

import _component  # noqa: F401
import test_energy_guard as _eg  # noqa: E402
from activity_replay import SEQUENCES, T0, Replay, activity, drive_evidence

coordinator = _eg.coordinator
state_is_charging = _eg.energy_guard.state_is_charging


# -- the 0.7.22 rules, frozen ------------------------------------------------


def _shift_park_0722(shift: Any) -> bool | None:
    if isinstance(shift, str):
        return shift.strip().upper() == "P"
    if isinstance(shift, bool) or shift is None:
        return None
    try:
        return int(shift) in (3, 4)
    except (TypeError, ValueError):
        return None


def _vehicle_mode_0722(mode: str | None, shift: Any) -> str | None:
    """drive_evidence.vehicle_mode's gear rule, from the reported mode label."""
    shift_park = _shift_park_0722(shift)
    if isinstance(shift, str) and shift.strip().upper() not in ("P", "D", "R", "N"):
        shift_park = None
    elif not isinstance(shift, str) and shift_park is False:
        try:
            if int(shift) not in (0, 1, 2):
                shift_park = None
        except (TypeError, ValueError):
            shift_park = None
    if shift_park is False:
        return "Driving"
    if shift_park is True and mode == "Driving":
        return "Standby"
    return mode


class Views0722:
    """The 0.7.22 coordinator's views and the evidence behind them."""

    def __init__(self) -> None:
        self.held: Any = None
        self.last_motion_at = 0.0
        self.last_odometer_advance_at = 0.0

    def frame(self, now: float, data: Any, previous: Any, has_drive_data: bool) -> None:
        # note_drive_evidence
        view = drive_evidence.view(data)
        if view["moving"]:
            self.last_motion_at = now
        elif view["parked"] and has_drive_data:
            self.last_motion_at = 0.0
        # set_vehicle_data, issue #35
        if drive_evidence.odometer_advanced(previous, data):
            self.last_odometer_advance_at = now
            self.last_motion_at = self.last_odometer_advance_at
        self.held = data

    def rest_motion(self, now: float) -> None:
        self.last_motion_at = now

    def vehicle_parked(self) -> bool | None:
        drive = (((self.held or {}).get("msg_content") or {}).get("instant") or {}).get(
            "drive"
        )
        if not drive:
            return None
        try:
            speed = float(drive.get("speed"))
        except (TypeError, ValueError):
            speed = None
        if speed is not None and speed > 0:
            return False
        if drive.get("shift_state") is None:
            return None
        return _shift_park_0722(drive.get("shift_state"))

    def is_charging(self) -> bool:
        return state_is_charging(self.held)

    def motion_evidence_recent(self, now: float) -> bool:
        newest = max(self.last_motion_at, self.last_odometer_advance_at)
        return bool(newest) and (now - newest) < 900.0


# -- the gear ----------------------------------------------------------------

SHIFT_VALUES: tuple[Any, ...] = (
    None, True, False, 0, 1, 2, 3, 4, 5, 9, -1, 3.0, 4.7, 1.0,
    "P", "p", " p ", "D", "R", "N", "n", "X", "", "4", "3", [], {},
)


class TheGearReadsAsBefore(unittest.TestCase):
    def test_the_parked_verdict(self):
        for shift in SHIFT_VALUES:
            for speed in (None, 0, 0.0, 12):
                data = {"msg_content": {"instant": {"drive": {
                    "shift_state": shift, "speed": speed,
                }}}}
                legacy = Views0722()
                legacy.held = data
                with self.subTest(shift=shift, speed=speed):
                    self.assertIs(
                        drive_evidence.view(data)["parked"], legacy.vehicle_parked()
                    )

    def test_the_vehicle_mode(self):
        for shift in SHIFT_VALUES:
            for raw, label in ((None, None), (0, "Parked"), (1, "Standby"), (2, "Driving")):
                instant: dict[str, Any] = {"drive": {"shift_state": shift}}
                if raw is not None:
                    instant["ext"] = {"vehicleMode": raw}
                with self.subTest(shift=shift, mode=label):
                    self.assertEqual(
                        drive_evidence.vehicle_mode({"msg_content": {"instant": instant}}),
                        _vehicle_mode_0722(label, shift),
                    )

    def test_code_3_is_parked_to_the_views_and_not_to_the_state(self):
        data = {"msg_content": {"instant": {"drive": {"shift_state": 3, "speed": 0}}}}
        view = drive_evidence.view(data)
        self.assertIs(view["parked"], True)
        self.assertEqual(view["gear"], drive_evidence.GEAR_CODE_3)
        self.assertEqual(activity.GEAR_CODE_3, drive_evidence.GEAR_CODE_3)
        facts = activity.facts_from_state(
            data, drive_view=drive_evidence.view, is_charging=state_is_charging
        )
        self.assertIsNone(facts.parked)


# -- the replays ---------------------------------------------------------------


def _coordinator():
    coord = _eg._coordinator_with(None)
    coord.door_data_timestamp = None
    return coord


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


def replay_views(name: str) -> list[tuple[float, str, dict[str, Any], dict[str, Any]]]:
    """Replay a sequence through a coordinator and the 0.7.22 rules.

    Returns (t, kind, new views, 0.7.22 views) after each step. Every frame
    carries an odometer, advanced 5 km where the sequence says it advanced.
    """
    played = Replay()
    SEQUENCES[name](played)
    coord = _coordinator()
    legacy = Views0722()
    clock = _Clock()
    odometer = 1000.0
    rows = []
    with mock.patch.object(coordinator.time, "time", clock), \
            mock.patch.object(coordinator, "_LOGGER"):
        for t, kind, data, kw in played.steps:
            clock.now = now = T0 + t
            if kind in ("full", "partial", "restored"):
                if kw.get("odometer_advanced"):
                    odometer += 5
                data = copy.deepcopy(data)
                data["msg_content"]["instant"]["odometer"] = {"total_mileage": odometer}
            if kind == "restored":
                coord._last_full_data = data
                coord.state_is_restored = True
                legacy.held = data
            elif kind in ("full", "partial"):
                has_drive = kw.get("drive_reported", True)
                previous = coord._last_full_data
                accepted = coord.set_vehicle_data(
                    {
                        **data,
                        "frame_kind": kind,
                        "has_drive_data": has_drive,
                        "has_interval_drive": kw.get("interval_reported", False),
                    }
                )
                if accepted:
                    legacy.frame(now, coord._last_full_data, previous, has_drive)
            elif kind == "widget" and kw.get("moving"):
                # What the REST merge does when the widget shows motion.
                coord.last_motion_at = coordinator.time.time()
                legacy.rest_motion(now)
            elif kind == "hint":
                coord.set_charging_hint(kw["seconds"])
            new = {
                "vehicle_parked": coord.vehicle_parked,
                "is_charging": coord.is_charging,
                "motion_evidence_recent": coord.motion_evidence_recent(),
                "last_motion_at": coord.last_motion_at,
                "last_odometer_advance_at": coord.last_odometer_advance_at,
            }
            old = {
                "vehicle_parked": legacy.vehicle_parked(),
                "is_charging": legacy.is_charging(),
                "motion_evidence_recent": legacy.motion_evidence_recent(now),
                "last_motion_at": legacy.last_motion_at,
                "last_odometer_advance_at": legacy.last_odometer_advance_at,
            }
            rows.append((t, kind, new, old))
    return rows


class TheViewsReplayAsBefore(unittest.TestCase):
    def test_every_sequence_step_by_step(self):
        for name in SEQUENCES:
            for t, kind, new, old in replay_views(name):
                with self.subTest(sequence=name, t=t, step=kind):
                    self.assertEqual(new, old)

    def test_the_replays_exercise_every_view(self):
        """Parity over sequences that never change a view would prove little."""
        seen: dict[str, set[Any]] = {}
        for name in SEQUENCES:
            for _, _, new, _ in replay_views(name):
                for key in ("vehicle_parked", "is_charging", "motion_evidence_recent"):
                    seen.setdefault(key, set()).add(new[key])
        self.assertEqual(seen["vehicle_parked"], {True, False, None})
        self.assertEqual(seen["is_charging"], {True, False})
        self.assertEqual(seen["motion_evidence_recent"], {True, False})

    def test_the_odometer_outlasts_a_p_in_the_views(self):
        """#35 kept: the views still say moving after P while the odometer
        evidence lasts; the state has already left driving."""
        rows = replay_views("parking_ends_a_drive_the_odometer_showed")
        last = rows[-1][2]
        self.assertIs(last["vehicle_parked"], True)
        self.assertTrue(last["motion_evidence_recent"])

    def test_a_held_gear_is_motion_to_the_views(self):
        rows = replay_views("a_partial_without_a_drive_block_over_a_held_gear")
        merged = next(new for t, _, new, _ in rows if t == 1000)
        self.assertEqual(merged["last_motion_at"], T0 + 1000)
        self.assertTrue(merged["motion_evidence_recent"])

    def test_the_hint_is_not_charging(self):
        rows = replay_views("a_charging_hint_is_not_a_charge")
        hinted = next(new for t, kind, new, _ in rows if kind == "hint")
        self.assertFalse(hinted["is_charging"])
        self.assertTrue(rows[-1][2]["is_charging"])

    def test_the_coordinator_holds_the_evidence_in_the_tracker(self):
        coord = _coordinator()
        coord.last_motion_at = 5.0
        coord.last_odometer_advance_at = 7.0
        self.assertEqual(coord.activity.view_motion_at, 5.0)
        self.assertEqual(coord.activity.view_odometer_at, 7.0)


class TheMovingCodes(unittest.TestCase):
    def test_the_tracker_names_the_views_rule(self):
        tracker = activity.ActivityTracker()
        self.assertEqual(tracker.moving_code(T0, True), "parked")
        self.assertEqual(tracker.moving_code(T0, None), "no_evidence")
        self.assertEqual(tracker.moving_code(T0, False), "not_parked")
        tracker.note_drive(T0, moving=True, parked=False, allow_clear=True)
        self.assertEqual(tracker.moving_code(T0 + 1, True), "motion_evidence")
        tracker.note_odometer_advance(T0 + 2)
        tracker.note_drive(T0 + 3, moving=False, parked=True, allow_clear=True)
        self.assertEqual(tracker.moving_code(T0 + 4, True), "odometer_evidence")
        self.assertEqual(
            tracker.moving_code(T0 + 2 + activity.MOTION_SECONDS, True), "parked"
        )

    def test_a_merged_p_does_not_clear_the_views_motion(self):
        tracker = activity.ActivityTracker()
        tracker.view_motion_at = T0  # what the REST merge's motion does
        tracker.note_drive(T0 + 1, moving=False, parked=True, allow_clear=False)
        self.assertTrue(tracker.motion_recent(T0 + 2))
        tracker.note_drive(T0 + 3, moving=False, parked=True, allow_clear=True)
        self.assertFalse(tracker.motion_recent(T0 + 4))


if __name__ == "__main__":
    unittest.main()
