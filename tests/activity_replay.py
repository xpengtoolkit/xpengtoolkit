"""Replay observation sequences through the vehicle activity state (issue #51).

A pure module, not a test: ``tests/test_activity.py`` asserts on these
sequences, and step 2 replays the same ones through the existing views to show
the two agree. Nothing here imports Home Assistant.

A *sequence* is a function that feeds a :class:`Replay` the observations the
coordinator would see, in order and with their times in seconds:

* ``full`` / ``partial`` - an accepted vehicle state, built with :func:`frame`
  and reduced to facts by the same ``drive_evidence.view`` and
  ``energy_guard.state_is_charging`` the coordinator passes in;
* ``force`` / ``passive`` - a request sent;
* ``stub`` - a request answered by the cloud alone (empty instant, no
  interval; the stubs ``mqtt_client`` already refuses as data, such as a
  repeated interval, never reach the tracker);
* ``widget`` - a REST widget sample (motion, battery, lock and climate);
* ``hint`` - the ``xpeng.charging_hint`` service armed for some seconds. Not an
  observation of the car: the tracker ignores it, and the views keep it out
  of ``is_charging`` (it only raises the request cadence);
* ``tick`` - a timer firing with nothing new.

Each sequence is one seen in logs from real cars, with the values that
mattered and nothing that identifies the car. :data:`SEQUENCES` names them;
:func:`play` replays one and returns the :class:`Replay`, whose ``steps``
record the observations (for replaying elsewhere) and whose ``history``
records the state after each.
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Any, Callable

import _component


def load(name: str):
    """Load an integration module by path, as the tests do."""
    key = f"{name}_under_test"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(
        key, _component.module_path(f"{name}.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


activity = load("activity")
drive_evidence = load("drive_evidence")
energy_guard = load("energy_guard")

P, D = 4, 1
#: Replays run at a realistic epoch, so no timestamp is ever 0.
T0 = 1_765_000_000.0
#: Switched on, ignition on, climate on: the car with someone in it.
ON = {"power_mode": 1, "igon": 2, "hvac": 1}


def frame(
    *,
    power_mode: int | None = 0,
    igon: int = 0,
    shift: int | None = P,
    speed: float = 0.0,
    hvac: int = 0,
    lock: int | None = 1,
    soc: float | None = None,
    charging_state: int | None = None,
    gun: int | None = None,
    connector: int | None = None,
    charge_power: float | None = None,
    interval_speed: float | None = None,
) -> dict[str, Any]:
    """A vehicle state with only the fields the activity reads."""
    instant: dict[str, Any] = {"hvac": {"hvac_on": hvac}}
    if power_mode is not None:
        instant["power"] = {"power_mode": power_mode, "car_igon_state": igon}
    if shift is not None:
        instant["drive"] = {"shift_state": shift, "speed": speed}
    if lock is not None:
        instant["door"] = {"driver_door_lock_st": lock}
    charge: dict[str, Any] = {}
    if soc is not None:
        charge["battery_soc"] = soc
    if charging_state is not None:
        charge["charging_state"] = charging_state
    if gun is not None:
        charge["charge_gun_status"] = gun
    if connector is not None:
        charge["charge_connector_status"] = connector
    if charge:
        instant["charge"] = charge
    content: dict[str, Any] = {"instant": instant}
    interval: dict[str, Any] = {}
    if charge_power is not None:
        interval["charge"] = {"power": charge_power}
    if interval_speed is not None:
        # The car sends it as a string.
        interval["drive"] = {"speed": f"{interval_speed:f}"}
    if interval:
        content["interval"] = interval
    return {"msg_content": content}


def facts(data: dict[str, Any], **kw: Any):
    """Reduce a state to facts with the coordinator's own drive/charge rules."""
    return activity.facts_from_state(
        data,
        drive_view=drive_evidence.view,
        is_charging=energy_guard.state_is_charging,
        **kw,
    )


class Replay:
    """Feed observations through a tracker; record them and its transitions."""

    def __init__(self) -> None:
        self.tracker = activity.ActivityTracker()
        #: (t, state, reason) for each transition.
        self.log: list[tuple[float, str | None, str]] = []
        #: (t, kind, data, keywords) for each observation, in order.
        self.steps: list[tuple[float, str, Any, dict[str, Any]]] = []
        #: (t, state) after each observation.
        self.history: list[tuple[float, str | None]] = []

    def _step(self, t: float, kind: str, data: Any = None, **kw: Any) -> "Replay":
        self.steps.append((t, kind, data, kw))
        now = T0 + t
        tracker = self.tracker
        if kind in ("full", "partial"):
            tracker.observe_frame(now, kind, facts(data, **kw))
        elif kind == "restored":
            tracker.restore(facts(data, **kw))
        elif kind == "stub":
            tracker.observe_stub(now)
        elif kind in ("force", "passive"):
            tracker.observe_request(now, kind == "force")
        elif kind == "widget":
            tracker.observe_widget(now, **kw)
        change = tracker.evaluate(now)
        if change is not None:
            self.log.append((now, change.state, change.reason))
        self.history.append((t, tracker.state))
        return self

    def restored(self, data: dict[str, Any]) -> "Replay":
        """A state restored from disk at startup (not a report)."""
        return self._step(0.0, "restored", data)

    def full(self, t: float, data: dict[str, Any], **kw: Any) -> "Replay":
        return self._step(t, "full", data, **kw)

    def partial(self, t: float, data: dict[str, Any], **kw: Any) -> "Replay":
        return self._step(t, "partial", data, **kw)

    def stub(self, t: float) -> "Replay":
        return self._step(t, "stub")

    def force(self, t: float) -> "Replay":
        return self._step(t, "force")

    def passive(self, t: float) -> "Replay":
        return self._step(t, "passive")

    def widget(self, t: float, **kw: Any) -> "Replay":
        return self._step(t, "widget", **kw)

    def hint(self, t: float, seconds: float) -> "Replay":
        return self._step(t, "hint", seconds=seconds)

    def tick(self, t: float) -> "Replay":
        return self._step(t, "tick")

    @property
    def states(self) -> list[str | None]:
        """The states entered, in order."""
        return [state for _, state, _ in self.log]

    @property
    def state(self) -> str | None:
        return self.tracker.state

    def state_at(self, t: float) -> str | None:
        """The state after the last observation at or before ``t``."""
        found = None
        for at, state in self.history:
            if at > t:
                break
            found = state
        return found


#: name -> sequence. Each docstring says what was observed.
SEQUENCES: dict[str, Callable[[Replay], None]] = {}


def sequence(fn: Callable[[Replay], None]) -> Callable[[Replay], None]:
    SEQUENCES[fn.__name__] = fn
    return fn


def play(name: str) -> Replay:
    """Replay the named sequence from a fresh tracker."""
    replay = Replay()
    SEQUENCES[name](replay)
    return replay


# -- drives ----------------------------------------------------------------


@sequence
def a_short_drive(r: Replay) -> None:
    """Unlocked, switched on in P, driven, back in P, off and locked."""
    r.full(0, frame(lock=0))
    r.full(40, frame(lock=0, power_mode=1, igon=2))
    r.partial(70, frame(power_mode=1, igon=2, shift=D, speed=30))
    r.partial(400, frame(power_mode=1, igon=2, shift=D, speed=50))
    r.full(700, frame(power_mode=1, igon=2))
    r.full(760, frame(power_mode=0))
    r.tick(760 + activity.QUIET_SECONDS + 1)


@sequence
def a_drive_the_pushes_did_not_describe(r: Replay) -> None:
    """The pushes stop in P; only REST shows the odometer moving (#35).

    At 130 s a partial without its own drive block replays the old P, which
    must not end the drive; at 200 s a frame with its own P does.
    """
    r.full(0, frame(power_mode=1, igon=2))
    r.widget(100, moving=True, motion_reason="odometer 1000 -> 1004 km")
    r.partial(130, frame(power_mode=1, igon=2), drive_reported=False)
    r.full(200, frame(power_mode=1, igon=2))


@sequence
def an_odometer_advance_outlasts_a_stale_park(r: Replay) -> None:
    """An odometer advance with an unchanged P lasts the motion window."""
    r.full(0, frame(power_mode=1, igon=2))
    r.full(60, frame(power_mode=1, igon=2), odometer_advanced=True)
    r.tick(60 + activity.MOTION_SECONDS + 1)


@sequence
def parking_ends_a_drive_the_odometer_showed(r: Replay) -> None:
    """On since the morning, the drive seen only as a REST odometer advance.

    The car pushed a shift out of P, nothing during the drive, then the shift
    into P (1702 s) and, a minute later, switched off.
    """
    r.full(0, frame(**ON))
    r.widget(100, moving=True, motion_reason="odometer 1 km ahead")
    r.partial(104, frame(**ON, shift=D))
    r.partial(1700, frame(**ON, shift=D), odometer_advanced=True)
    r.partial(1702, frame(**ON))
    r.full(1800, frame(power_mode=0, hvac=0))


@sequence
def shift_code_3_neither_ends_nor_shows_a_drive(r: Replay) -> None:
    """D, then code 3 for 6-47 s while rolling at 1-3 km/h, then D again.

    When parking, code 3 for a few seconds (900 s) before P (913 s); and code
    3 from P (1000 s) is not a drive either.
    """
    r.full(0, frame(**ON))
    r.partial(60, frame(**ON, shift=D, speed=30))
    r.partial(600, frame(**ON, shift=3))
    r.partial(647, frame(**ON, shift=D))
    r.partial(900, frame(**ON, shift=3))
    r.partial(913, frame(**ON))
    r.partial(1000, frame(**ON, shift=3))
    r.tick(1001)


@sequence
def a_partial_without_a_drive_block_over_a_held_gear(r: Replay) -> None:
    """Driving, then nothing with a drive block for a while; a partial
    without its own drive block (1000 s) is merged onto the held state, whose
    gear is still D; then P (1300 s).

    The views count the held D as motion again (their clock is stamped at
    1000 s); the state counts only a gear the frame reported itself, so its
    drive has run out by then.
    """
    r.partial(0, frame(**ON, shift=D, speed=40))
    r.partial(1000, frame(**ON, shift=D, speed=40), drive_reported=False)
    r.full(1300, frame(**ON))


@sequence
def setting_off_in_code_3(r: Replay) -> None:
    """Switched on in P; the car shifts to code 3 and rolls at 1-3 km/h for
    15 s before it reports D (45 s). That speed comes only in partials with an
    empty instant and a new interval (30 s, 36 s): no drive block of their own.

    After P (600 s), a partial that does not change the interval (650 s) still
    carries the last speed in the merged state: not motion. Standing still,
    the interval speed goes to 0 (690 s); then the car rolls a few metres in
    code 3 and is put back in P without ever reporting D (700-720 s).
    """
    r.full(0, frame(**ON, interval_speed=0))
    r.partial(30, frame(**ON, interval_speed=1.69),
              drive_reported=False, interval_reported=True)
    r.partial(36, frame(**ON, interval_speed=2.87),
              drive_reported=False, interval_reported=True)
    r.partial(45, frame(**ON, shift=D, speed=5, interval_speed=2.87))
    r.partial(600, frame(**ON, interval_speed=1.2))
    r.partial(650, frame(**ON, interval_speed=1.2), drive_reported=False)
    r.partial(690, frame(**ON, interval_speed=0),
              drive_reported=False, interval_reported=True)
    r.partial(700, frame(**ON, shift=3, interval_speed=0))
    r.partial(705, frame(**ON, shift=3, interval_speed=2.7),
              drive_reported=False, interval_reported=True)
    r.partial(720, frame(**ON, interval_speed=0))


@sequence
def switching_off_ends_motion_evidence(r: Replay) -> None:
    r.full(0, frame(power_mode=1, igon=2))
    r.full(60, frame(power_mode=1, igon=2), odometer_advanced=True)
    r.full(120, frame(power_mode=0))


@sequence
def manoeuvring_before_a_trip(r: Replay) -> None:
    """Switched on (power mode 2), moved, off for 24 s, on again, moved, then
    40 min on in P with the climate on, and away.

    Power mode 2 had not been seen before: with the ignition on, it is on.
    """
    r.full(0, frame(hvac=1))                                   # pre-heating
    r.partial(1396, frame(power_mode=2, igon=2, hvac=1))
    r.partial(1400, frame(power_mode=2, igon=2, hvac=1, shift=D, speed=3))
    r.partial(1422, frame(power_mode=2, igon=2, hvac=1))
    r.partial(1434, frame(power_mode=0, hvac=1))
    r.partial(1458, frame(**ON))
    r.partial(1484, frame(**ON, shift=D, speed=4))
    r.partial(1502, frame(**ON))
    r.tick(1502 + 2400)
    r.partial(3920, frame(**ON, shift=D, speed=20))


# -- charging --------------------------------------------------------------


@sequence
def a_charge_started_by_the_wallbox(r: Replay) -> None:
    """The car sleeps; the charger starts; the car pushes nothing.

    The REST widget shows the battery rising (2000 s), then a force-upload is
    answered. The charge ends at the car's limit; it goes quiet and sleeps.
    """
    r.full(0, frame(soc=65))
    r.force(300).stub(300.4).tick(316)
    r.widget(2000, soc=66)
    r.force(2001).full(2002, frame(soc=66, charging_state=2))
    r.full(9000, frame(soc=90, charging_state=0))
    r.tick(9000 + activity.QUIET_SECONDS + 1)


@sequence
def the_widget_catching_up_after_a_charge(r: Replay) -> None:
    """The charge ended at 90%; twenty minutes later the widget went 89% ->
    90%. Then one force-upload the sleeping car ignores (1500 s)."""
    r.full(0, frame(soc=90, charging_state=0))
    r.widget(1200, soc=89).widget(1320, soc=90)
    r.force(1500).stub(1500.3).tick(1520)


@sequence
def the_last_percent_of_a_charge(r: Replay) -> None:
    """The car reports 89% while charging, then the charge ending at its 90%
    limit (360 s); two minutes later the widget shows 90% (480 s). That is
    the percent the charge added, not a new charge.

    The car's next full state says 90% (1000 s); after that, a widget at 91%
    (1500 s) is a rise again.
    """
    r.full(0, frame(soc=89, charging_state=2))
    r.partial(360, frame(charging_state=0))
    r.widget(480, soc=90)
    r.full(1000, frame(soc=90, charging_state=0))
    r.widget(1500, soc=91)


@sequence
def a_stub_followed_by_the_full_state(r: Replay) -> None:
    """A woken car's answer: the cloud's stub, then the state ~0.6 s later."""
    r.full(0, frame(soc=80, charging_state=2))
    r.force(60).stub(60.06).full(60.66, frame(soc=80, charging_state=2))
    r.tick(90)


@sequence
def a_widget_charge_after_an_unanswered_request(r: Replay) -> None:
    r.full(0, frame(soc=65))
    r.force(700).stub(700.3).tick(716)
    r.widget(900, soc=66)


@sequence
def a_charging_car_on_p_comfort(r: Replay) -> None:
    """Plugged in and charging with the cabin kept on, then comfort off."""
    r.full(0, frame(**ON, soc=70, charging_state=2))
    r.partial(3600, frame(power_mode=0, hvac=0, soc=80, charging_state=2))
    r.full(7000, frame(power_mode=0, soc=90, charging_state=0))


@sequence
def power_without_a_cable_is_not_a_charge(r: Replay) -> None:
    """Power mode 1, ignition off, in P, unplugged, with interval charge
    power and the connector fields saying there is no cable (#50). The start
    then completes (30 s): ignition on."""
    r.full(0, frame(
        power_mode=1, igon=0, charging_state=15, gun=0, connector=7,
        charge_power=1638,
    ))
    r.partial(30, frame(power_mode=1, igon=2))


@sequence
def charge_power_alone_is_a_charge(r: Replay) -> None:
    """An external charger (#50): interval charge power and no charging_state,
    with nothing ruling out a cable, and no drive block. Then the power stops
    (1800 s)."""
    r.full(0, frame(shift=None, soc=60, charge_power=7.2))
    r.partial(1800, frame(shift=None, soc=64, charge_power=0))


@sequence
def a_charging_hint_is_not_a_charge(r: Replay) -> None:
    """A wallbox integration arms the charging hint (700 s) for a sleeping
    car; the car reports its charge only at 1000 s."""
    r.full(0, frame(soc=50)).tick(activity.QUIET_SECONDS + 1)
    r.hint(700, seconds=900).tick(760)
    r.full(1000, frame(soc=51, charging_state=2))


@sequence
def the_link_drops_during_a_charge(r: Replay) -> None:
    """Charging at 2.2 kW, the car pushing every 5 s. The link to the cloud
    went silent: two force-uploads got nothing back, not even the cloud's
    stub. After the reconnect (290 s) the car pushed its charge every 5 s,
    only partials, for eight minutes before its next full state."""
    charging = frame(soc=84, charging_state=2, charge_power=2.2)
    r.full(0, charging)
    for t in range(5, 60, 5):
        r.partial(t, charging)
    r.force(60).force(120).tick(136)
    for t in range(290, 780, 5):
        r.partial(t, charging)
    r.full(780, frame(soc=85, charging_state=2, charge_power=2.2))


# -- not answering, and sleep ----------------------------------------------


@sequence
def a_restored_charge_on_a_car_that_never_answers(r: Replay) -> None:
    """A cached "charging" restored at startup, for a car that sleeps (or
    cannot wake): each force-upload gets only a stub. Then a passive query
    answered by an awake car (400 s)."""
    r.restored(frame(charging_state=2, soc=70))
    for i in range(3):
        t = 60.0 * i
        r.force(t).stub(t + 0.3)
    r.tick(120 + activity.ANSWER_SECONDS)
    r.passive(400).full(401, frame(soc=70))


@sequence
def a_car_that_falls_silent_while_switched_on(r: Replay) -> None:
    """Parked, switched on, climate on, answering every 20 s; then nothing,
    with no switch-off reported (the car lost power)."""
    r.full(0, frame(**ON))
    for t in (20, 40, 60):
        r.force(t).full(t + 0.4, frame(**ON))
    r.force(80).force(100)
    r.tick(116)


@sequence
def only_the_cloud_answering_a_switched_on_car(r: Replay) -> None:
    """The same, seen through one force-upload: the cloud's empty reply and
    nothing after it. Back in range later (2000 s), switched off."""
    r.full(0, frame(**ON))
    r.force(400).stub(400.3).tick(420)
    r.full(2000, frame(power_mode=0))


@sequence
def only_the_cloud_answering_a_charging_car(r: Replay) -> None:
    """A charging car answers each request itself ~0.6 s after the cloud;
    only the cloud's reply, and nothing after it, means it has stopped."""
    r.full(0, frame(soc=80, charging_state=2))
    r.force(60).stub(60.2).tick(70).tick(76)


@sequence
def a_switch_off_the_car_did_not_report(r: Replay) -> None:
    """In P after a drive, unlocked, then nothing from the car.
    The widget showed the climate off after 8 min and the car locked after
    12; a force-upload later confirmed it off, and charging."""
    r.full(0, frame(**ON, shift=D, speed=40))
    r.partial(60, frame(**ON, lock=0))
    r.widget(540, locked=False, hvac_on=False)
    r.widget(780, locked=True, hvac_on=False)
    r.force(1800).full(1801, frame(soc=34, charging_state=2))


@sequence
def a_quiet_switched_on_car_is_not_put_away_without_the_widget(r: Replay) -> None:
    """On in P, quiet for half an hour with the climate on (1800 s). Then
    the widget shows it locked with the climate off (1900 s), and the car
    reports itself still on (1901 s): that widget sample is now older than the
    car's last word, which is no evidence."""
    r.full(0, frame(**ON))
    r.widget(900, locked=False, hvac_on=True)
    r.widget(1200, locked=True, hvac_on=True)
    r.tick(1800)
    r.widget(1900, locked=True, hvac_on=False)
    r.partial(1901, frame(**ON))
    r.tick(1901 + activity.QUIET_SECONDS - 1)


@sequence
def a_cloud_answer_to_a_passive_query(r: Replay) -> None:
    """On in P with the climate on, the car-on poll stopped at its cap; the
    watchdog's passive query got only the cloud's reply. The car was still
    on. Later switched off (500 s), and another passive query (800 s)."""
    r.full(0, frame(**ON))
    r.passive(400).stub(400.06).tick(420)
    r.full(500, frame(power_mode=0))
    r.passive(800).stub(800.06).tick(820)
    r.tick(500 + activity.QUIET_SECONDS + 1)


@sequence
def the_climate_keeps_a_quiet_car_awake(r: Replay) -> None:
    r.full(0, frame(hvac=1))
    r.tick(activity.QUIET_SECONDS * 3)


@sequence
def an_unlock_is_a_moment_not_a_state(r: Replay) -> None:
    """Asleep, unlocked (1000 s) and left unlocked."""
    r.full(0, frame(lock=1)).tick(activity.QUIET_SECONDS + 1)
    r.partial(1000, frame(lock=0))
    r.tick(1000 + max(activity.UNLOCK_SECONDS, activity.QUIET_SECONDS) + 1)


@sequence
def passive_queries_never_count_as_unanswered(r: Replay) -> None:
    r.full(0, frame())
    for i in range(10):
        r.passive(700 + 60 * i)
    r.tick(2000)
