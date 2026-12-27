#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The vehicle activity state, and replays of the sequences that motivated it.

    python3 tests/test_activity.py
    python3 -m unittest discover -s tests -v

Issue #51, step 1: one explicit state for what the car is doing - asleep,
awake, on_in_p, not_ready, driving, charging or not_answering - derived from
the frames, stubs, requests and REST samples the integration already sees.
Nothing acts on it yet; these tests pin the states so the next steps can move
behaviour onto them safely.

The sequences live in ``activity_replay`` (a pure module, so step 2 can replay
the same ones through the existing views); this file asserts what each one
must produce.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from activity_replay import (  # noqa: E402
    D,
    SEQUENCES,
    T0,
    Replay,
    activity,
    facts,
    frame,
    play,
)

A = activity

class FactsFromState(unittest.TestCase):
    def test_switched_on_is_power_mode_or_ignition(self):
        self.assertTrue(facts(frame(power_mode=1, igon=2)).power_on)
        self.assertTrue(facts(frame(power_mode=0, igon=2)).power_on)
        self.assertFalse(facts(frame(power_mode=0)).power_on)
        self.assertIsNone(facts(frame(power_mode=None)).power_on)

    def test_motion_parking_and_lock(self):
        moving = facts(frame(shift=D, speed=40))
        self.assertTrue(moving.moving)
        self.assertFalse(moving.parked)
        parked = facts(frame(lock=0))
        self.assertTrue(parked.parked)
        self.assertFalse(parked.moving)
        self.assertFalse(parked.locked)
        self.assertIsNone(facts(frame(lock=None)).locked)

    def test_charging_uses_the_coordinators_rule(self):
        self.assertTrue(facts(frame(charging_state=2)).charging)
        # Power with the connector fields ruling a cable out is not a charge.
        half_on = frame(
            power_mode=1, charging_state=15, gun=0, connector=7, charge_power=1638
        )
        self.assertFalse(facts(half_on).charging)

    def test_placeholder_soc_is_not_a_reading(self):
        self.assertIsNone(facts(frame(soc=-1)).soc)
        self.assertEqual(facts(frame(soc=70)).soc, 70.0)


class Divergences(unittest.TestCase):
    def test_nothing_to_compare_while_unknown(self):
        self.assertEqual(
            activity.divergences(None, legacy_moving=True, legacy_charging=True), []
        )

    def test_agreement_and_each_disagreement(self):
        self.assertEqual(
            activity.divergences(
                activity.CHARGING, legacy_moving=False, legacy_charging=True
            ),
            [],
        )
        self.assertEqual(
            activity.divergences(
                activity.NOT_ANSWERING, legacy_moving=False, legacy_charging=True
            ),
            ["charging: legacy=True activity=not_answering"],
        )
        self.assertEqual(
            activity.divergences(
                activity.ON_IN_P, legacy_moving=True, legacy_charging=False
            ),
            ["moving: legacy=True activity=on_in_p"],
        )

    def test_each_side_names_the_rule_it_followed(self):
        # Observed: in P after a drive, the existing views still said moving
        # for fifteen minutes, on the odometer advance of the last few metres.
        self.assertEqual(
            activity.divergences(
                activity.ON_IN_P,
                legacy_moving=True,
                legacy_charging=False,
                code="switched_on",
                legacy_moving_code="odometer_evidence",
                legacy_charging_code="not_charging",
            ),
            ["moving: legacy=True (odometer_evidence) "
             "activity=on_in_p (switched_on)"],
        )

    def test_legacy_moving_codes(self):
        code = activity.legacy_moving_code
        self.assertEqual(code(moving=False, vehicle_parked=True,
                              last_motion_at=0, last_odometer_advance_at=0),
                         "parked")
        self.assertEqual(code(moving=False, vehicle_parked=None,
                              last_motion_at=0, last_odometer_advance_at=0),
                         "no_evidence")
        self.assertEqual(code(moving=True, vehicle_parked=False,
                              last_motion_at=5, last_odometer_advance_at=0),
                         "not_parked")
        # A P clears the motion time; the odometer's outlasts it (#35).
        self.assertEqual(code(moving=True, vehicle_parked=True,
                              last_motion_at=0, last_odometer_advance_at=5),
                         "odometer_evidence")
        self.assertEqual(code(moving=True, vehicle_parked=None,
                              last_motion_at=9, last_odometer_advance_at=5),
                         "motion_evidence")
        for value in ("parked", "no_evidence", "not_parked",
                      "odometer_evidence", "motion_evidence"):
            self.assertIn(value, activity.LEGACY_CODES)

    def test_legacy_charging_codes(self):
        code = activity.legacy_charging_code
        self.assertEqual(code(False, frame()), "not_charging")
        self.assertEqual(code(True, frame(charging_state=2)), "charging_state")
        self.assertEqual(code(True, frame(charge_power=2.2)), "charge_power")


class Scenarios(unittest.TestCase):
    """The sequences in ``activity_replay``, and what each must produce."""

    def test_every_sequence_is_asserted_here(self):
        tested = {name[len("test_"):] for name in dir(self) if name.startswith("test_")}
        self.assertEqual(sorted(set(SEQUENCES) - tested), [])

    def test_every_reason_code_is_declared(self):
        for name in SEQUENCES:
            r = play(name)
            with self.subTest(sequence=name):
                self.assertIn(r.tracker.code, A.REASON_CODES)

    def test_unknown_until_the_car_reports(self):
        r = Replay().restored(frame(charging_state=2, soc=70)).tick(0)
        self.assertIsNone(r.state)
        self.assertEqual(r.log, [])

    def test_a_short_drive(self):
        r = play("a_short_drive")
        self.assertEqual(
            r.states,
            [A.AWAKE, A.ON_IN_P, A.DRIVING, A.ON_IN_P, A.AWAKE, A.ASLEEP],
        )
        self.assertEqual(r.log[0][2], "the car was just unlocked")

    def test_a_drive_the_pushes_did_not_describe(self):
        r = play("a_drive_the_pushes_did_not_describe")
        self.assertEqual(r.state_at(100), A.DRIVING)
        self.assertEqual(r.log[1][2], "REST: odometer 1000 -> 1004 km")
        self.assertEqual(r.state_at(130), A.DRIVING)    # an old P replayed
        self.assertEqual(r.state, A.ON_IN_P)            # its own P

    def test_an_odometer_advance_outlasts_a_stale_park(self):
        r = play("an_odometer_advance_outlasts_a_stale_park")
        self.assertEqual(r.state_at(60), A.DRIVING)
        self.assertEqual(r.log[1][2], "the odometer advanced")
        self.assertEqual(r.state, A.ON_IN_P)

    def test_parking_ends_a_drive_the_odometer_showed(self):
        r = play("parking_ends_a_drive_the_odometer_showed")
        self.assertEqual(r.state_at(1702), A.ON_IN_P)
        self.assertEqual(r.states, [A.ON_IN_P, A.DRIVING, A.ON_IN_P, A.AWAKE])

    def test_shift_code_3_neither_ends_nor_shows_a_drive(self):
        r = play("shift_code_3_neither_ends_nor_shows_a_drive")
        self.assertEqual(r.state_at(600), A.DRIVING)
        self.assertEqual(r.states, [A.ON_IN_P, A.DRIVING, A.ON_IN_P])
        self.assertEqual(r.state, A.ON_IN_P)

    def test_a_partial_without_a_drive_block_over_a_held_gear(self):
        r = play("a_partial_without_a_drive_block_over_a_held_gear")
        # The held D is not a report: the drive ran out at 900 s.
        self.assertEqual(r.state_at(1000), A.ON_IN_P)
        self.assertEqual(r.states, [A.DRIVING, A.ON_IN_P])

    def test_setting_off_in_code_3(self):
        r = play("setting_off_in_code_3")
        # The speed in the interval partial is the drive's start, not the D.
        self.assertEqual(r.state_at(0), A.ON_IN_P)
        self.assertEqual(r.state_at(30), A.DRIVING)
        self.assertEqual(r.state_at(600), A.ON_IN_P)
        # A merged speed the frame did not report is not motion.
        self.assertEqual(r.state_at(650), A.ON_IN_P)
        # Code 3 alone is not a drive; its speed is, without a D.
        self.assertEqual(r.state_at(700), A.ON_IN_P)
        self.assertEqual(r.state_at(705), A.DRIVING)
        self.assertEqual(r.state, A.ON_IN_P)

    def test_switching_off_ends_motion_evidence(self):
        r = play("switching_off_ends_motion_evidence")
        self.assertEqual(r.state_at(60), A.DRIVING)
        self.assertEqual(r.state, A.AWAKE)

    def test_manoeuvring_before_a_trip(self):
        r = play("manoeuvring_before_a_trip")
        self.assertEqual(
            r.states,
            [A.AWAKE, A.ON_IN_P, A.DRIVING, A.ON_IN_P, A.AWAKE, A.ON_IN_P,
             A.DRIVING, A.ON_IN_P, A.DRIVING],
        )
        self.assertEqual(r.state_at(3900), A.ON_IN_P)

    def test_a_charge_started_by_the_wallbox(self):
        r = play("a_charge_started_by_the_wallbox")
        self.assertEqual(r.state_at(316), A.ASLEEP)
        self.assertEqual(r.state_at(2000), A.CHARGING)
        self.assertEqual(r.log[2][2], "REST: battery 65% -> 66%")
        self.assertEqual(r.state_at(2002), A.CHARGING)
        self.assertEqual(
            r.states, [A.AWAKE, A.ASLEEP, A.CHARGING, A.AWAKE, A.ASLEEP]
        )

    def test_the_widget_catching_up_after_a_charge(self):
        # Catching up with the car is not a rise; one ignored force-upload
        # is not "not answering".
        r = play("the_widget_catching_up_after_a_charge")
        self.assertEqual(r.states, [A.AWAKE, A.ASLEEP])

    def test_the_last_percent_of_a_charge(self):
        r = play("the_last_percent_of_a_charge")
        self.assertEqual(r.state_at(360), A.AWAKE)
        # The percent the ended charge added is not a new charge.
        self.assertEqual(r.state_at(480), A.AWAKE)
        # Once the car has reported it, a rise above it is.
        self.assertEqual(r.state_at(1500), A.CHARGING)

    def test_a_stub_followed_by_the_full_state(self):
        self.assertEqual(play("a_stub_followed_by_the_full_state").states, [A.CHARGING])

    def test_a_widget_charge_after_an_unanswered_request(self):
        r = play("a_widget_charge_after_an_unanswered_request")
        self.assertEqual(r.state_at(716), A.ASLEEP)
        self.assertEqual(r.state, A.CHARGING)

    def test_a_charging_car_on_p_comfort(self):
        # Charging wins over on_in_p; switching the comfort off leaves it.
        r = play("a_charging_car_on_p_comfort")
        self.assertEqual(r.states, [A.CHARGING, A.AWAKE])

    def test_power_without_a_cable_is_not_a_charge(self):
        r = play("power_without_a_cable_is_not_a_charge")
        self.assertEqual(r.states, [A.NOT_READY, A.ON_IN_P])
        self.assertEqual(
            r.log[0][2], "power mode 1 with the ignition off: not ready to drive"
        )

    def test_charge_power_alone_is_a_charge(self):
        r = play("charge_power_alone_is_a_charge")
        self.assertEqual(r.states, [A.CHARGING, A.AWAKE])
        self.assertEqual(r.log[0][2], "the car reports a charge")

    def test_a_charging_hint_is_not_a_charge(self):
        r = play("a_charging_hint_is_not_a_charge")
        self.assertEqual(r.state_at(760), A.ASLEEP)
        self.assertEqual(r.states, [A.AWAKE, A.ASLEEP, A.CHARGING])

    def test_the_link_drops_during_a_charge(self):
        r = play("the_link_drops_during_a_charge")
        self.assertEqual(r.state_at(136), A.NOT_ANSWERING)
        # The car's first push after the reconnect answers the requests:
        # partials are the car, reachable, as much as a full state is.
        self.assertEqual(r.state_at(290), A.CHARGING)
        self.assertEqual(r.states, [A.CHARGING, A.NOT_ANSWERING, A.CHARGING])

    def test_a_restored_charge_on_a_car_that_never_answers(self):
        r = play("a_restored_charge_on_a_car_that_never_answers")
        self.assertEqual(r.state_at(135), A.NOT_ANSWERING)
        self.assertEqual(r.log[0][2], "2 force-uploads in a row unanswered")
        # A passive query answered by an awake car ends it.
        self.assertEqual(r.state, A.AWAKE)

    def test_a_car_that_falls_silent_while_switched_on(self):
        r = play("a_car_that_falls_silent_while_switched_on")
        self.assertEqual(r.states, [A.ON_IN_P, A.NOT_ANSWERING])
        self.assertEqual(r.tracker.code, "unanswered")

    def test_only_the_cloud_answering_a_switched_on_car(self):
        r = play("only_the_cloud_answering_a_switched_on_car")
        self.assertEqual(r.state_at(420), A.NOT_ANSWERING)
        self.assertEqual(
            r.log[1][2],
            "the car was switched on, but only the cloud answered a force-upload",
        )
        self.assertEqual(r.state, A.AWAKE)

    def test_only_the_cloud_answering_a_charging_car(self):
        r = play("only_the_cloud_answering_a_charging_car")
        self.assertEqual(r.state_at(70), A.CHARGING)
        self.assertEqual(r.state, A.NOT_ANSWERING)

    def test_a_switch_off_the_car_did_not_report(self):
        r = play("a_switch_off_the_car_did_not_report")
        self.assertEqual(r.state_at(540), A.ON_IN_P)        # still unlocked
        self.assertEqual(r.state_at(780), A.ASLEEP)
        self.assertIn("locked with the climate off", r.log[2][2])
        # The car's own word wins again: here, a charge it reports.
        self.assertEqual(
            r.states, [A.DRIVING, A.ON_IN_P, A.ASLEEP, A.CHARGING]
        )

    def test_a_quiet_switched_on_car_is_not_put_away_without_the_widget(self):
        r = play("a_quiet_switched_on_car_is_not_put_away_without_the_widget")
        self.assertEqual(r.state_at(1800), A.ON_IN_P)
        # Quiet, then a widget showing it put away: asleep. Then the car
        # speaks, and that widget sample is older than its last word.
        self.assertEqual(r.states, [A.ON_IN_P, A.ASLEEP, A.ON_IN_P])
        self.assertEqual(r.state, A.ON_IN_P)

    def test_a_cloud_answer_to_a_passive_query(self):
        r = play("a_cloud_answer_to_a_passive_query")
        self.assertEqual(r.state_at(420), A.ON_IN_P)
        # Switched off: the same reply does not put it to sleep early.
        self.assertEqual(r.state_at(820), A.AWAKE)
        self.assertEqual(r.state, A.ASLEEP)

    def test_the_climate_keeps_a_quiet_car_awake(self):
        r = play("the_climate_keeps_a_quiet_car_awake")
        self.assertEqual(r.state, A.AWAKE)
        self.assertEqual(r.tracker.reason, "the climate is on")
        self.assertEqual(r.tracker.code, "climate_on")

    def test_an_unlock_is_a_moment_not_a_state(self):
        r = play("an_unlock_is_a_moment_not_a_state")
        self.assertEqual(r.state_at(1000), A.AWAKE)
        # Still unlocked, but the moment has passed and the car is quiet.
        self.assertEqual(r.states, [A.AWAKE, A.ASLEEP, A.AWAKE, A.ASLEEP])

    def test_passive_queries_never_count_as_unanswered(self):
        r = play("passive_queries_never_count_as_unanswered")
        self.assertEqual(r.state, A.ASLEEP)
        self.assertEqual(r.tracker.unanswered(T0 + 2000), 0)

    def test_steps_are_recorded_for_replaying_elsewhere(self):
        r = play("a_short_drive")
        self.assertEqual([kind for _, kind, _, _ in r.steps],
                         ["full", "full", "partial", "partial", "full", "full", "tick"])
        again = Replay()
        for t, kind, data, kw in r.steps:
            getattr(again, kind)(t, data, **kw) if data is not None else (
                getattr(again, kind)(t, **kw)
            )
        self.assertEqual(again.states, r.states)


if __name__ == "__main__":
    unittest.main()
