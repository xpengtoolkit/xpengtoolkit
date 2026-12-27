"""What the car is doing, as one explicit state with the reason it was reached.

Today that question is answered in several places at once: the coordinator's
``vehicle_parked``, ``is_charging`` and ``motion_evidence_recent()``, the MQTT
client's ``car_power_on``, and the timestamps each request loop compares for
itself. Each is right on its own terms, but nothing says "the car is now
charging" or "the car is not answering", and several bugs came from those views
drifting apart (issue #51).

This module is the single answer. It is fed four kinds of observation:

* an accepted vehicle state (full or partial), reduced to :class:`Facts`;
* a request the integration sent (a force-upload, or a passive query);
* a request answered by the cloud alone (an empty instant and no interval).
  Only after a force-upload does that mean the car did not respond: a passive
  query is answered by the cloud alone even while the car is switched on;
* a REST widget sample (motion or a rising battery the pushes did not show);

and :meth:`ActivityTracker.evaluate` turns what it holds into one of
:data:`STATES`, with the rule that decided it as one of :data:`REASON_CODES`,
in a fixed order of precedence:

1. ``not_answering`` - force-uploads went unanswered: a property of the
   request history, not something the car reports. A request is answered by
   anything the car sends after it, a partial as much as a full state.
   Whatever the last state said, it cannot be refreshed, so it is not
   evidence of anything any more.
2. ``driving`` - the car showed motion recently: a gear other than P or a speed
   in a frame that carried its own drive block, an odometer advance, or REST
   motion evidence.
3. ``charging`` - the car reports a charge (``energy_guard.state_is_charging``),
   or the widget shows the battery above what the car last reported.
4. ``asleep`` - only the cloud answered a force-upload, and nothing followed; or
   ``not_answering``, if the car was last switched on or charging, since such
   a car reports switching off rather than falling silent.
5. ``not_ready`` - power mode 1 with the ignition off: a start that did not
   complete. Observed on a car that could not be started, for as long as
   that lasted.
   ``on_in_p`` - the car reports itself switched on (power mode or ignition).
   A car last seen switched on counts as switched off once it has been quiet
   for a while and a newer widget sample shows it locked with the climate
   off: the car does not always report switching off.
6. ``awake`` - the climate is on, the car was just unlocked, or it reported
   within the last few minutes.
7. ``asleep`` - otherwise: nothing has come from the car for a while.

Pure: no Home Assistant import and no sibling import (the tests load it by
path). The caller extracts :class:`Facts` with :func:`facts_from_state`, giving
it the drive and charging rules the coordinator already uses, so both read a
state the same way.

Step 1 of issue #51: nothing acts on the state yet. The coordinator evaluates
it next to the existing views, exposes it on a diagnostic sensor, and logs
where the two disagree, so the states can be checked against real cars before
anything is driven by them. Step 2: the views are defined here too, over the
same readers and the evidence this tracker holds, with their rules unchanged
(see "The views" below).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

ASLEEP = "asleep"
AWAKE = "awake"
ON_IN_P = "on_in_p"
NOT_READY = "not_ready"
DRIVING = "driving"
CHARGING = "charging"
NOT_ANSWERING = "not_answering"

#: ``drive_evidence.GEAR_CODE_3``, the gear ``drive_view`` reports for shift
#: code 3; repeated so this module keeps no sibling import.
GEAR_CODE_3 = "3"

#: Every state the tracker can be in, for the enum sensor's options.
STATES: tuple[str, ...] = (
    ASLEEP, AWAKE, ON_IN_P, NOT_READY, DRIVING, CHARGING, NOT_ANSWERING,
)

#: How long a request may take to be answered. A force-upload that wakes the
#: car is answered within a second or two; a stub arrives first and the full
#: state about half a second later, so a stub only means "asleep" once this
#: has passed without anything after it. Same figure as
#: ``poll_status.FORCE_UPLOAD_ANSWER_SECONDS``.
ANSWER_SECONDS = 15.0

#: Force-uploads in a row without an answer before the car counts as not
#: answering. Same figure as the car-on poll's ``AWAKE_POLL_MAX_MISSES``: a car
#: that is awake answers every one within a second, so two misses in a row
#: already mean it has gone. (The periodic query waits for three before it
#: stops waking the car; that is a decision about cost, not about the state.)
MAX_UNANSWERED = 2

#: How long motion evidence lasts. Same window as the coordinator's
#: ``MOTION_EVIDENCE_SECONDS``: a drive the payloads did not describe still
#: counts, and a car parked after it falls back within a quarter of an hour.
MOTION_SECONDS = 900.0

#: How long the widget's evidence of a charge lasts without the car confirming
#: it. The car is asked for a full state as soon as the widget shows it, so a
#: real charge is confirmed well within this.
WIDGET_CHARGE_SECONDS = 900.0

#: Unlocking is a moment, not a state: a car left unlocked at home is not
#: awake because of it. Same window as the car-on poll's.
UNLOCK_SECONDS = 600.0

#: A car that reports nothing for this long, and gives no other sign of being
#: awake, is taken to be asleep. Parked cars stop pushing within a few minutes.
QUIET_SECONDS = 600.0


@dataclass(frozen=True)
class Facts:
    """What one accepted vehicle state says, reduced to what the states need.

    ``drive_reported`` is whether the frame carried its own drive block: only
    then may ``parked`` clear the motion evidence (a merged-in old P must not
    wipe it, see ``coordinator.note_drive_evidence``).

    ``interval_moving`` is a speed above zero in an interval drive block that
    this frame itself changed. The car sets off in code 3 and rolls for 5 to 15
    s before it reports D, and that speed comes only in partials with an empty
    instant and a new interval: no drive block, so ``moving`` alone would wait
    for the D, and a car that rolls a few metres in code 3 never reports one.
    """

    power_on: bool | None = None
    #: Ignition on (``car_igon_state`` 2); None when the frame had no power.
    ignition_on: bool | None = None
    moving: bool = False
    parked: bool | None = None
    drive_reported: bool = True
    interval_moving: bool = False
    charging: bool = False
    hvac_on: bool = False
    locked: bool | None = None
    soc: float | None = None
    odometer_advanced: bool = False


def _section(data: Any, name: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    content = data.get("msg_content", data)
    instant = content.get("instant") if isinstance(content, dict) else None
    section = instant.get(name) if isinstance(instant, dict) else None
    return section if isinstance(section, dict) else {}


def facts_from_state(
    data: Any,
    *,
    drive_view: Callable[[Any], dict[str, Any]],
    is_charging: Callable[[Any], bool],
    drive_reported: bool = True,
    interval_reported: bool = False,
    odometer_advanced: bool = False,
) -> Facts:
    """Read an accepted vehicle state into :class:`Facts`.

    ``drive_view`` and ``is_charging`` are ``drive_evidence.view`` and
    ``energy_guard.state_is_charging``: passed in rather than imported so this
    module stays loadable on its own, and so the tracker reads parking and
    charging exactly as the coordinator does. ``interval_reported`` is whether
    this frame changed the interval drive block (see :class:`Facts`).
    """
    power = _section(data, "power")
    power_on: bool | None = None
    ignition_on: bool | None = None
    if power:
        ignition_on = power.get("car_igon_state") == 2
        # Same rule as mqtt_client._track_power_state: switched on is power
        # mode 1 or ignition 2; pre-conditioning alone is neither.
        power_on = power.get("power_mode") == 1 or power.get("car_igon_state") == 2
    view = drive_view(data) or {}
    parked = view.get("parked")
    if parked and view.get("gear") == GEAR_CODE_3:
        # Code 3 is parked to the views (drive_evidence.PARK_SHIFT_CODES), but
        # the car also reports it rolling at 1-3 km/h mid-drive and for a few
        # seconds before P (4): it neither ends a drive nor shows one.
        parked = None
    door = _section(data, "door")
    lock = door.get("driver_door_lock_st")
    interval_speed: float | None
    try:
        interval_speed = float(view.get("interval_speed"))
    except (TypeError, ValueError):
        interval_speed = None
    soc = _section(data, "charge").get("battery_soc")
    try:
        soc = float(soc) if soc is not None and float(soc) >= 0 else None
    except (TypeError, ValueError):
        soc = None
    return Facts(
        power_on=power_on,
        ignition_on=ignition_on,
        moving=bool(view.get("moving")),
        parked=parked,
        drive_reported=drive_reported,
        interval_moving=bool(
            interval_reported and interval_speed is not None and interval_speed > 0
        ),
        charging=bool(is_charging(data)),
        hvac_on=_section(data, "hvac").get("hvac_on") == 1,
        locked=None if lock is None else lock != 0,
        soc=soc,
        odometer_advanced=odometer_advanced,
    )


@dataclass
class Transition:
    """A change of state, for the log and the sensor's attributes."""

    state: str | None
    previous: str | None
    reason: str
    at: float
    #: The reason as one of :data:`REASON_CODES`, for logs and reports.
    code: str = ""


@dataclass
class ActivityTracker:
    """Holds the observations and derives the state from them."""

    facts: Facts | None = None
    last_frame_at: float | None = None
    last_full_at: float = 0.0
    stub_at: float = 0.0
    motion_at: float = 0.0
    motion_reason: str | None = None
    motion_code: str = "gear_or_speed"
    odometer_at: float = 0.0
    unlocked_at: float = 0.0
    car_soc: float | None = None
    car_soc_at: float = 0.0
    #: When the car last reported a charge ending (charging, then not).
    charge_ended_at: float = 0.0
    widget_charge_at: float = 0.0
    widget_charge_reason: str | None = None
    #: The lock and climate of the newest widget sample that had them.
    widget_state_at: float = 0.0
    widget_locked: bool | None = None
    widget_hvac_on: bool | None = None
    #: Force-uploads sent since the car last reported anything.
    forces: list[float] = field(default_factory=list)
    state: str | None = None
    reason: str = "no report from the car yet"
    code: str = "no_report_yet"
    since: float = 0.0
    previous: str | None = None
    #: The views' motion evidence (see "The views" below): the coordinator's
    #: ``last_motion_at`` and ``last_odometer_advance_at`` are these. Kept
    #: apart from ``motion_at`` / ``odometer_at`` above because the views and
    #: the state end a drive differently, and the views keep their rules.
    view_motion_at: float = 0.0
    view_odometer_at: float = 0.0

    # -- observations --------------------------------------------------------

    def restore(self, facts: Facts) -> None:
        """Seed the facts of a state restored from disk.

        They are not a report: the state stays unknown until the car (or an
        unanswered request) says something, but the lock and the battery are
        known for comparing what comes next.
        """
        self.facts = facts
        self.car_soc = facts.soc

    def observe_frame(self, now: float, kind: str | None, facts: Facts) -> None:
        """An accepted vehicle state: ``kind`` is ``"full"`` or ``"partial"``."""
        before = self.facts
        self.facts = facts
        self.last_frame_at = now
        # Any state the car sends answers the requests before it, a partial
        # as much as a full state: it is the car, reachable. Observed: the
        # link to the cloud went silent for five minutes during a charge;
        # after the reconnect the car pushed its charge every 5 s, and only
        # partials, for eight minutes before its next full state.
        self.forces.clear()
        if kind == "full":
            self.last_full_at = now
            self.widget_charge_at = 0.0
            if facts.soc is not None:
                self.car_soc = facts.soc
                self.car_soc_at = now
        if before is not None and before.charging and not facts.charging:
            self.charge_ended_at = now
        if (facts.drive_reported and facts.moving) or facts.interval_moving:
            self.motion_at = now
            self.motion_reason = "the car reports a gear or speed"
            self.motion_code = "gear_or_speed"
        elif facts.drive_reported and facts.parked:
            self.motion_at = 0.0
        if facts.odometer_advanced:
            self.odometer_at = now
            self.motion_reason = "the odometer advanced"
            self.motion_code = "odometer"
        # An odometer advance outlasts a P (issue #35: an old drive block can
        # replay one), but not a P the car has just shifted into, nor the car
        # being switched off: both are changes, so they are fresh, and they
        # end the drive now rather than when the evidence runs out.
        shifted_to_p = (
            facts.drive_reported
            and facts.parked
            and before is not None
            and before.parked is not True
        )
        switched_off = (
            before is not None and before.power_on and facts.power_on is False
        )
        if shifted_to_p or switched_off:
            self.motion_at = 0.0
            self.odometer_at = 0.0
        if facts.locked is False and (before is None or before.locked is not False):
            self.unlocked_at = now
        elif facts.locked:
            self.unlocked_at = 0.0

    def observe_stub(self, now: float) -> None:
        """Only the cloud answered a request.

        That means the car did not answer only when the request was a
        force-upload: a passive query is answered by the cloud alone even
        while the car is switched on (observed: 1 of 28 passive queries
        answered by the car, 499 of 501 force-uploads).
        """
        if self.forces and now - self.forces[-1] < ANSWER_SECONDS:
            self.stub_at = now

    def observe_request(self, now: float, force: bool) -> None:
        """A state request was sent. Only a force-upload expects an answer."""
        if force:
            self.forces.append(now)

    def observe_widget(
        self,
        now: float,
        *,
        moving: bool = False,
        motion_reason: str | None = None,
        soc: float | None = None,
        locked: bool | None = None,
        hvac_on: bool | None = None,
    ) -> None:
        """A REST widget sample, with the motion evidence read from it."""
        if locked is not None and hvac_on is not None:
            self.widget_state_at = now
            self.widget_locked = locked
            self.widget_hvac_on = hvac_on
        if moving:
            self.motion_at = now
            self.motion_reason = f"REST: {motion_reason or 'the car is moving'}"
            self.motion_code = "rest_motion"
        # Only a battery above what the car itself last reported is a charge:
        # the widget lags, and catching up with the car is not a rise.
        # Observed: a widget going 89% -> 90% twenty minutes after the car had
        # reported 90% and stopped charging.
        #
        # A charge that ended after the car's last battery reading may have
        # added a percent the car has not reported yet, so the widget may show
        # one more. Observed: the car reported 89%, then the end of a charge at
        # its 90% limit; two minutes later the widget showed 90%.
        allowed = self.car_soc
        if allowed is not None and self.charge_ended_at > self.car_soc_at:
            allowed += 1
        if soc is not None and allowed is not None and soc > allowed:
            self.widget_charge_at = now
            self.widget_charge_reason = (
                f"REST: battery {self.car_soc:.0f}% -> {soc:.0f}%"
            )

    # -- the views' motion evidence ---------------------------------------------

    def note_drive(
        self, now: float, *, moving: bool, parked: bool | None, allow_clear: bool
    ) -> None:
        """An accepted state's drive verdict, for the views' motion evidence.

        ``moving`` and ``parked`` are ``drive_evidence.view``'s for the held
        state. Motion counts whether or not the frame carried its own drive
        block; only a frame that did (``allow_clear``) may clear it with P, so
        a merged-in old P cannot wipe REST motion evidence. Code 3 is P here.
        """
        if moving:
            self.view_motion_at = now
        elif parked and allow_clear:
            self.view_motion_at = 0.0

    def note_odometer_advance(self, now: float) -> None:
        """The odometer moved (issue #35): motion, whatever the drive block says.

        Its own clock survives a P, so a stale drive block cannot reset the
        only evidence that the car is moving. It also stamps the motion clock,
        which the watchdog's moving-car escalation reads on its own.
        """
        self.view_odometer_at = now
        self.view_motion_at = now

    def motion_recent(self, now: float, seconds: float = MOTION_SECONDS) -> bool:
        """The views' ``motion_evidence_recent``: either clock within ``seconds``.

        A recent window, not a latch: a car parked after a drive falls back to
        the sleeping-car cadence once it runs out.
        """
        newest = max(self.view_motion_at, self.view_odometer_at)
        return bool(newest) and (now - newest) < seconds

    def moving_code(self, now: float, parked: bool | None) -> str:
        """Which rule makes the views say moving, or not (:data:`LEGACY_CODES`)."""
        return legacy_moving_code(
            moving=moving_view(parked, self.motion_recent(now)),
            vehicle_parked=parked,
            last_motion_at=self.view_motion_at,
            last_odometer_advance_at=self.view_odometer_at,
        )

    # -- derivation ----------------------------------------------------------

    def unanswered(self, now: float) -> int:
        """Force-uploads the car has not answered that are past answering.

        Request history, not anything the car reports: a force-upload is
        answered by whatever the car sends after it, and only an answer clears
        it.
        """
        return sum(1 for sent in self.forces if now - sent >= ANSWER_SECONDS)

    def _switched_off_by_widget(self, now: float) -> bool:
        """A car last seen switched on, that the app data shows put away.

        The car does not always report switching off (observed: in P after a
        drive, the last push came 18 s after the shift; the widget showed the
        climate off 8 min later and the car locked 12 min later, and the
        force-upload that followed confirmed it off). Silence alone is not
        enough - a car on in P can be silent for half an hour - but silence, a
        lock and the climate off, all newer than the car's last word, are.
        """
        if self.last_frame_at is None or now - self.last_frame_at < QUIET_SECONDS:
            return False
        return (
            self.widget_state_at > self.last_frame_at
            and self.widget_locked is True
            and self.widget_hvac_on is False
        )

    def derive(self, now: float) -> tuple[str | None, str, str]:
        """The state the observations add up to now: (state, code, reason).

        ``code`` is one of :data:`REASON_CODES`; ``reason`` says the same in
        words, with the figures that mattered.
        """
        missed = self.unanswered(now)
        if missed >= MAX_UNANSWERED:
            return NOT_ANSWERING, "unanswered", (
                f"{missed} force-uploads in a row unanswered"
            )
        if self.last_frame_at is None:
            return None, "no_report_yet", "no report from the car yet"
        facts = self.facts or Facts()
        put_away = bool(facts.power_on) and self._switched_off_by_widget(now)
        newest_motion = max(self.motion_at, self.odometer_at)
        if newest_motion and now - newest_motion < MOTION_SECONDS:
            return DRIVING, self.motion_code, (
                self.motion_reason or "the car is moving"
            )
        widget_charge = bool(
            self.widget_charge_at
            and now - self.widget_charge_at < WIDGET_CHARGE_SECONDS
        )
        no_answer = (
            self.stub_at > self.last_frame_at
            and now - self.stub_at >= ANSWER_SECONDS
        )
        if widget_charge and self.widget_charge_at > self.stub_at:
            # Newer than any unanswered request: the battery is rising now.
            return CHARGING, "rest_battery_rising", (
                self.widget_charge_reason or "REST: battery rising"
            )
        if no_answer:
            # Only the cloud answered. A car that was off has gone to sleep;
            # one that was switched on or charging does not fall silent like
            # that (switching off is reported), so it has stopped answering:
            # lost power or coverage, and what it last said is not current.
            if (facts.power_on and not put_away) or facts.charging:
                was = "switched on" if facts.power_on else "charging"
                return NOT_ANSWERING, "cloud_only_answer", (
                    f"the car was {was}, but only the cloud answered a force-upload"
                )
            return ASLEEP, "cloud_only_answer", (
                "only the cloud answered a force-upload"
            )
        if facts.charging:
            return CHARGING, "car_reports_charge", "the car reports a charge"
        if widget_charge:
            return CHARGING, "rest_battery_rising", (
                self.widget_charge_reason or "REST: battery rising"
            )
        if put_away:
            quiet = now - self.last_frame_at
            return ASLEEP, "rest_put_away", (
                f"REST: locked with the climate off, nothing from the car for "
                f"{quiet / 60:.0f} min (its switching off was not reported)"
            )
        if facts.power_on and facts.ignition_on is False:
            return NOT_READY, "ignition_off", (
                "power mode 1 with the ignition off: not ready to drive"
            )
        if facts.power_on:
            return ON_IN_P, "switched_on", "the car is switched on"
        if facts.hvac_on:
            return AWAKE, "climate_on", "the climate is on"
        if self.unlocked_at and now - self.unlocked_at < UNLOCK_SECONDS:
            return AWAKE, "unlocked", "the car was just unlocked"
        quiet = now - self.last_frame_at
        if quiet < QUIET_SECONDS:
            return AWAKE, "reporting", "the car is reporting"
        return ASLEEP, "quiet", f"nothing from the car for {quiet / 60:.0f} min"

    def evaluate(self, now: float) -> Transition | None:
        """Re-derive the state; return the transition if it changed."""
        state, code, reason = self.derive(now)
        if state == self.state:
            # Same state, possibly for a newer reason: keep the one that
            # entered it, which is the useful one in a report.
            return None
        transition = Transition(state, self.state, reason, now, code)
        self.previous, self.state = self.state, state
        self.reason, self.code, self.since = reason, code, now
        return transition


#: Why the tracker is in its state, one code per rule in :meth:`derive`.
REASON_CODES: tuple[str, ...] = (
    "no_report_yet",
    "unanswered",          # MAX_UNANSWERED force-uploads past answering
    "gear_or_speed",       # a frame with its own drive block shows motion
    "odometer",            # the odometer advanced
    "rest_motion",         # REST motion evidence
    "rest_battery_rising",  # the widget battery above the car's own figure
    "cloud_only_answer",   # only the cloud answered a force-upload
    "car_reports_charge",  # energy_guard.state_is_charging
    "rest_put_away",       # quiet, then the widget shows locked, climate off
    "ignition_off",        # power mode 1 with the ignition off
    "switched_on",
    "climate_on",
    "unlocked",
    "reporting",           # reported within QUIET_SECONDS
    "quiet",               # nothing for QUIET_SECONDS
)

# -- the views ---------------------------------------------------------------
#
# The coordinator's three views answer narrower questions than the state, and
# each has an edge that is deliberate. They are defined here, next to the
# state, and computed from the same readers (issue #51, step 2); what they
# return is unchanged, which the replay sequences check step by step.
#
# ``vehicle_parked`` - ``drive_evidence.view(held)["parked"]``: True for P or
#   shift code 3, False for another gear or a speed, None when the held state
#   has no readable drive block. It is a verdict about the gear, not the
#   opposite of moving: a car in P whose odometer advances is parked *and*
#   moving (#35), and None counts as not moving. The energy guards key on it.
# ``is_charging`` - ``energy_guard.state_is_charging(held)``: charging_state
#   2, or interval charge power with no cable ruled out (#50). The external
#   charging hint (the ``xpeng.charging_hint`` service) is deliberately not
#   part of it: the hint only makes the integration ask more often, and never
#   wakes the car, so it is an input to the request cadence, not a view.
# ``motion_evidence_recent()`` - :meth:`ActivityTracker.motion_recent` over
#   the evidence recorded by ``note_drive`` and ``note_odometer_advance``,
#   and the REST merge's motion (the coordinator stamps ``last_motion_at``,
#   which is ``view_motion_at``).
#
# Where the state disagrees with them, the views keep their rules here and the
# difference is logged (``divergences``); changing a view is a separate,
# deliberate change.


def moving_view(parked: bool | None, motion_recent: bool) -> bool:
    """The views' "moving": the request cadence's notion of driving."""
    return parked is False or motion_recent


#: Why the existing views say what they say, as ``divergences`` reports it.
#: Moving: ``vehicle_parked is False`` (``not_parked``), else the newer of
#: ``last_motion_at`` (``motion_evidence``) and ``last_odometer_advance_at``
#: (``odometer_evidence``) within ``MOTION_EVIDENCE_SECONDS``; not moving is
#: ``parked`` or ``no_evidence``. Charging: ``charging_state`` 2
#: (``charging_state``), else interval charge power with no cable ruled out
#: (``charge_power``); not charging is ``not_charging``.
LEGACY_CODES: tuple[str, ...] = (
    "not_parked", "motion_evidence", "odometer_evidence", "parked",
    "no_evidence", "charging_state", "charge_power", "not_charging",
)


def divergences(
    state: str | None,
    *,
    legacy_moving: bool,
    legacy_charging: bool,
    code: str | None = None,
    legacy_moving_code: str | None = None,
    legacy_charging_code: str | None = None,
) -> list[str]:
    """Where the existing views disagree with the activity state.

    Empty while the state is unknown: there is nothing to compare yet.
    ``legacy_moving`` is ``vehicle_parked is False or motion_evidence_recent()``,
    the cadence's notion of driving; ``legacy_charging`` is ``is_charging``.
    Each side carries its reason code when given (``code`` for the activity,
    the ``legacy_*_code`` ones from :data:`LEGACY_CODES`), so a log line says
    which rule each side followed. No ages or figures: an unchanged
    disagreement must compare equal, so it is logged once.
    """
    if state is None:
        return []

    def side(value: Any, why: str | None) -> str:
        return f"{value} ({why})" if why else f"{value}"

    found = []
    if legacy_moving != (state == DRIVING):
        found.append(
            f"moving: legacy={side(legacy_moving, legacy_moving_code)} "
            f"activity={side(state, code)}"
        )
    if legacy_charging != (state == CHARGING):
        found.append(
            f"charging: legacy={side(legacy_charging, legacy_charging_code)} "
            f"activity={side(state, code)}"
        )
    return found


def legacy_moving_code(
    *,
    moving: bool,
    vehicle_parked: bool | None,
    last_motion_at: float,
    last_odometer_advance_at: float,
) -> str:
    """Which rule made the existing views say moving, or not (LEGACY_CODES)."""
    if not moving:
        return "parked" if vehicle_parked else "no_evidence"
    if vehicle_parked is False:
        return "not_parked"
    if last_odometer_advance_at > last_motion_at:
        return "odometer_evidence"
    return "motion_evidence"


def legacy_charging_code(charging: bool, state: Any) -> str:
    """Which rule made ``is_charging`` say what it says (LEGACY_CODES)."""
    if not charging:
        return "not_charging"
    if _section(state, "charge").get("charging_state") == 2:
        return "charging_state"
    return "charge_power"
