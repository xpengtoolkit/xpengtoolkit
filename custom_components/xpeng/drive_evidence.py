"""What one vehicle-state payload says about driving, and where it says it.

Born from a user report (issue #3, capture of 2026-10-21): during a drive the
integration spent 45 minutes sending passive queries and receiving 309-byte
stubs, while the dashboard's speed sensor and the GPS tracker read
``interval.drive.*`` and the parked/moving classifier read ``instant.drive.*``.
Upstream logged neither, so the capture could not say which field had misled
the classifier - which is the gap this module starts closing.

Two jobs, both pure so a test can pin them without a car:

* :func:`view` reads one payload into the handful of fields the classifier and
  the diagnostics need - instant speed and shift_state, interval speed, GPS
  presence - and returns the parked verdict together with the reason it reached
  it. The rules are exactly the ones ``XPengDataCoordinator.vehicle_parked``
  has always used; they live here now so they are testable and so the verdict
  and its explanation cannot drift apart.
* ``moving`` in that view answers a different question from the verdict: "was
  the car moving the last time it reported?". ``parked is None`` means *no
  evidence*, not parking - and ``interval`` speed is the field the car actually
  updates while it is being driven, which is why a missing or stale
  ``instant.drive`` block no longer has to be read as "parked".

``moving`` is what the watchdog uses to decide that a force-upload cannot wake
the car (see ``watchdog_policy.should_escalate_moving``), so it errs towards
"No" on anything it cannot read.

The same question has a second source when the push fan-out is wedged: the
REST widget fallback keeps arriving while the state topic is silent. An
odometer that is ahead of the held state, or a drive state that is not P, is
movement the pushes have not delivered - see :func:`rest_motion_evidence`.
Issue #3's 2026-10-23 capture is that gap: 426 minutes with nothing meaningful
from the pusher while the REST odometer advanced 67 km and the watchdog stayed
inside the 12 h sleeping-car budget.
"""

from __future__ import annotations

from typing import Any

#: Shift encodings seen on this platform: strings from the MQTT push and small
#: ints from the REST widget. 3 and 4 both mean P on the measurements we have.
PARK_SHIFT_CODES: tuple[int, ...] = (3, 4)

#: ``ext.vehicleMode`` that means the car is being driven (``const.VEHICLE_MODES``:
#: 0 Parked, 1 Standby, 2 Driving). Standby is deliberately *not* movement: the
#: car is parked, so the sleeping-car budget still applies.
VEHICLE_MODE_DRIVING: int = 2

#: Odometer readings are whole kilometres, so a difference this small is between
#: two snapshots of the same value rather than an advance.
ODOMETER_ADVANCE_TOLERANCE_KM: float = 0.5


def _dig(container: Any, keys: tuple[str, ...]) -> Any:
    node = container
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _as_float(value: Any) -> float | None:
    """A number, or None when the value is not one (bools are not numbers)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


#: What :func:`read_gear` returns for a value it can read but that names no
#: gear (a label other than P/D/R/N, or a code other than 0-4).
GEAR_UNKNOWN = "?"
#: What :func:`read_gear` returns for shift code 3. ``const.SHIFT_STATES``
#: labels it P and :data:`PARK_SHIFT_CODES` counts it as parked, but the car
#: also reports it mid-drive while rolling at 1-3 km/h and for a few seconds
#: before P (4), so the activity state reads it as neither parked nor moving.
GEAR_CODE_3 = "3"
#: Shift codes as the car sends them (``const.SHIFT_STATES``), without the
#: Home Assistant import.
_GEAR_CODES: dict[int, str] = {0: "N", 1: "D", 2: "R", 3: GEAR_CODE_3, 4: "P"}


def read_gear(shift: Any) -> str | None:
    """The gear a ``shift_state`` names: the one reading of the gear.

    ``"P"``, ``"D"``, ``"R"`` or ``"N"``; :data:`GEAR_CODE_3` for code 3;
    :data:`GEAR_UNKNOWN` for a value that can be read but names no gear; None
    when there is nothing to read. Labels come from the push, small ints from
    the REST widget. The parked verdict (:func:`view`), the vehicle mode
    (:func:`vehicle_mode`) and the activity state all read the gear through
    this, and differ only in what they make of code 3 and of an unknown value.
    """
    if isinstance(shift, str):
        label = shift.strip().upper()
        return label if label in ("P", "D", "R", "N") else GEAR_UNKNOWN
    if isinstance(shift, bool) or shift is None:
        return None
    try:
        code = int(shift)
    except (TypeError, ValueError):
        return None
    return _GEAR_CODES.get(code, GEAR_UNKNOWN)


def _shift_park(shift: Any) -> bool | None:
    """Whether a shift_state means parked; None when it cannot be read.

    P and code 3 (:data:`PARK_SHIFT_CODES`) are parked; any other readable
    value, a gear or not, is not.
    """
    gear = read_gear(shift)
    if gear is None:
        return None
    return gear in ("P", GEAR_CODE_3)


def view(state: Any) -> dict[str, Any]:
    """Read a vehicle state into the driving fields and the parked verdict.

    Returns a dict with the raw values (``shift_state``, ``instant_speed``,
    ``interval_speed``), ``gps`` as a ``(latitude, longitude)`` pair or None,
    the ``parked`` verdict (True / False / None), the ``reason`` behind it, and
    ``moving`` - the evidence the escalation policy acts on.
    """
    content = state.get("msg_content") if isinstance(state, dict) else None
    instant = content.get("instant") if isinstance(content, dict) else None
    drive = instant.get("drive") if isinstance(instant, dict) else None
    interval_drive = _dig(content, ("interval", "drive"))

    shift_state = drive.get("shift_state") if isinstance(drive, dict) else None
    instant_speed = drive.get("speed") if isinstance(drive, dict) else None
    interval_speed = (
        interval_drive.get("speed") if isinstance(interval_drive, dict) else None
    )
    latitude = (
        interval_drive.get("latitude") if isinstance(interval_drive, dict) else None
    )
    longitude = (
        interval_drive.get("longitude") if isinstance(interval_drive, dict) else None
    )
    gps = (
        (latitude, longitude)
        if latitude is not None and longitude is not None
        else None
    )

    parked: bool | None
    if not drive:
        parked, reason = None, "no instant.drive block"
    else:
        speed = _as_float(instant_speed)
        if speed is not None and speed > 0:
            parked, reason = False, f"instant speed {speed:g} km/h"
        elif shift_state is None:
            parked, reason = None, "no shift_state"
        else:
            shift_park = _shift_park(shift_state)
            if shift_park is None:
                parked, reason = None, f"unreadable shift_state {shift_state!r}"
            elif shift_park:
                parked, reason = True, f"shift_state {shift_state!r}"
            else:
                parked, reason = False, f"shift_state {shift_state!r}"

    interval_speed_kmh = _as_float(interval_speed)
    moving = parked is False or (
        interval_speed_kmh is not None and interval_speed_kmh > 0
    )
    return {
        "parked": parked,
        "reason": reason,
        "moving": moving,
        "gear": read_gear(shift_state) if drive else None,
        "shift_state": shift_state,
        "instant_speed": instant_speed,
        "interval_speed": interval_speed,
        "gps": gps,
        "coord_valid": coord_valid(state),
    }


def rest_motion_evidence(widget: Any, held: Any) -> tuple[bool, str | None]:
    """Whether a REST widget snapshot shows movement the pushes have not sent.

    Two signals count, either one sufficient:

    * the widget's ``odometer.total_mileage`` is ahead of the odometer the held
      state carries - the car has driven since the last accepted push;
    * the widget's own drive state is not P: ``drive.shift_state`` when the
      snapshot carries one (small ints from the widget, strings from a push),
      otherwise ``ext.vehicleMode`` == 2, Driving.

    Returns ``(evidence, reason)``; the reason is for the log line. Anything
    unreadable is "no evidence", never "parked". A positive answer is only used
    to justify one bounded force-upload outside the sleeping-car budget, so
    inventing movement would wake a sleeping car for nothing - and a Standby
    vehicle mode is not movement, the car is parked while it waits.
    """
    widget_odometer = _as_float(_dig(widget, ("odometer", "total_mileage")))
    held_odometer = _as_float(
        _dig(held, ("msg_content", "instant", "odometer", "total_mileage"))
    )
    if (
        widget_odometer is not None
        and held_odometer is not None
        and widget_odometer > held_odometer + ODOMETER_ADVANCE_TOLERANCE_KM
    ):
        return True, (
            f"odometer {widget_odometer:g} km is "
            f"{widget_odometer - held_odometer:g} km ahead of the held "
            f"{held_odometer:g} km"
        )

    shift_park = _shift_park(_dig(widget, ("drive", "shift_state")))
    if shift_park is False:
        return True, (
            f"drive.shift_state {_dig(widget, ('drive', 'shift_state'))!r} is not P"
        )

    mode = _as_float(_dig(widget, ("ext", "vehicleMode")))
    if mode is not None and int(mode) == VEHICLE_MODE_DRIVING:
        return True, "ext.vehicleMode is Driving"
    return False, None


def odometer_advanced(previous: Any, new: Any) -> bool:
    """Whether *new* carries an odometer ahead of *previous*'s.

    Issue #35 (2026-11-25, P7+): the drive block froze at P while the car was
    driven home, and every entity that reads ``instant.drive`` or the charge gun
    stayed stale for the whole drive and the charge that followed - but the
    odometer in the same frames kept climbing (496 -> 508 km). A car whose
    odometer advances is moving, whatever a possibly hours-old ``drive`` block
    says, so this is the evidence that keeps the cadence out of "parked" and
    lets a force-upload refresh the sections the pushes stopped carrying.

    Either side unknown is "no evidence": a missing odometer must never be read
    as movement, or a sleeping car's stub could become a wake.
    """
    before = _as_float(
        _dig(previous, ("msg_content", "instant", "odometer", "total_mileage"))
    )
    after = _as_float(_dig(new, ("msg_content", "instant", "odometer", "total_mileage")))
    if before is None or after is None:
        return False
    return after > before + ODOMETER_ADVANCE_TOLERANCE_KM


#: ``interval.drive.coordValid`` encodings. The car sets 1 when the coordinates
#: in this frame are a current fix and 0 when it is reporting its last known
#: position instead. Anything we cannot read is None - "the car did not say" -
#: and is treated as valid, so a car that never sends the flag keeps working.
_GPS_VALID_TRUE: tuple[str, ...] = ("1", "true", "yes", "valid")
_GPS_VALID_FALSE: tuple[str, ...] = ("0", "false", "no", "invalid", "")


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _GPS_VALID_TRUE:
            return True
        if text in _GPS_VALID_FALSE:
            return False
    return None


def coord_valid(state: Any) -> bool | None:
    """Whether the coordinates in *state* are a current fix, or None if unsaid.

    Reported from a G9 owner (2026-10-23): Home Assistant still showed the car at
    home after a drive, and a wake was needed before the new position appeared.
    The car's telemetry carries this flag for exactly that case - a frame whose
    coordinates are the last known position rather than a new one - and the
    integration was publishing whatever coordinates arrived, unconditionally.
    """
    content = state.get("msg_content") if isinstance(state, dict) else None
    return _as_bool(_dig(content, ("interval", "drive", "coordValid")))


def position(state: Any) -> tuple[float, float] | None:
    """The usable ``(latitude, longitude)`` in *state*, or None.

    ``0`` is not a position (the car sends it when it has none), and half a
    position is not one either - which is the same rule the device tracker has
    always applied.
    """
    content = state.get("msg_content") if isinstance(state, dict) else None
    drive = _dig(content, ("interval", "drive"))
    if not isinstance(drive, dict):
        return None
    latitude = _as_float(drive.get("latitude"))
    longitude = _as_float(drive.get("longitude"))
    if not latitude or not longitude:
        return None
    return (latitude, longitude)


def with_previous_fix(state: Any, previous_state: Any = None) -> Any:
    """Keep an unusable fix from being published as the car's position.

    When a frame says its coordinates are not a current fix (``coordValid`` is
    false) or carries no usable coordinates at all, the last valid position is
    carried forward instead - and with nothing to carry, the coordinates are
    dropped rather than published. Other fields in the frame are untouched, so
    a stale fix cannot take the rest of the telemetry with it.

    The same object comes back when there is nothing to repair, so callers can
    skip rebuilding the state by identity alone.
    """
    content = state.get("msg_content") if isinstance(state, dict) else None
    drive = _dig(content, ("interval", "drive"))
    if not isinstance(drive, dict):
        return state
    carries_coords = "latitude" in drive or "longitude" in drive
    if coord_valid(state) is not False and (
        position(state) is not None or not carries_coords
    ):
        return state
    previous = position(previous_state)
    repaired = dict(drive)
    if previous is None:
        repaired.pop("latitude", None)
        repaired.pop("longitude", None)
    else:
        repaired["latitude"], repaired["longitude"] = previous
    interval = content.get("interval")
    interval = dict(interval) if isinstance(interval, dict) else {}
    interval["drive"] = repaired
    return {**state, "msg_content": {**content, "interval": interval}}


def _position_reported(state: Any) -> bool:
    """Whether *state* carries a position from its own frame.

    Issue #76: a partial merged onto a full state keeps the baseline's
    interval.drive. The MQTT client records the frame's own provenance in
    ``has_fresh_position``; when that is absent (direct callers of the pure
    module), a partial without its own interval drive block did not report a
    position. A restored/full state without those flags is treated as a real
    observation, as before.
    """
    if not isinstance(state, dict):
        return True
    explicit = state.get("has_fresh_position")
    if isinstance(explicit, bool):
        return explicit
    if state.get("frame_kind") == "partial" and not state.get("has_interval_drive"):
        return False
    return True


class FixTracker:
    """The last position that was actually a fix, and how old it is.

    Fed every accepted state *after* :func:`with_previous_fix`, so an invalid
    frame reports the carried-forward position and does not look fresher than
    it is. ``fixed_at`` only moves when a frame marks the fix valid (or says
    nothing about validity and carries usable coordinates) AND the position
    came from that frame, not from a merged/retained baseline (issue #76).
    """

    def __init__(self) -> None:
        self.coord_valid: bool | None = None
        self.latitude: float | None = None
        self.longitude: float | None = None
        self.fixed_at: float | None = None

    @property
    def position(self) -> tuple[float, float] | None:
        if self.latitude is None or self.longitude is None:
            return None
        return (self.latitude, self.longitude)

    def observe(
        self,
        state: Any,
        now: float | None = None,
        *,
        position_reported: bool | None = None,
    ) -> None:
        """Record one accepted state's validity and, if usable, its position.

        ``now`` is where the fix came from in wall-clock seconds; None records
        the position without claiming a timestamp (used when restoring a cached
        state whose age is unknown). ``position_reported`` is whether the
        position came from the frame's own payload (issue #76); when None it is
        inferred from the frame's provenance flags.
        """
        self.coord_valid = coord_valid(state)
        found = position(state)
        if found is None:
            return
        self.latitude, self.longitude = found
        if position_reported is None:
            position_reported = _position_reported(state)
        if (
            position_reported
            and self.coord_valid is not False
            and now is not None
        ):
            self.fixed_at = now

    def age_seconds(self, now: float) -> float | None:
        if self.fixed_at is None:
            return None
        return max(0.0, now - self.fixed_at)


#: ``const.VEHICLE_MODES`` labels, repeated here so this module stays free of
#: Home Assistant imports and can be tested on its own.
_VEHICLE_MODE_LABELS: dict[int, str] = {0: "Parked", 1: "Standby", 2: "Driving"}


def vehicle_mode(state: Any) -> str | None:
    """The vehicle mode to show, checked against the gear the car reported.

    ``instant.ext.vehicleMode`` only arrives with a full state. While the car
    is driving it sends partials that carry ``instant.drive`` and no ``ext``,
    and a partial is merged onto the last full state, so the merged ``ext`` is
    whatever the car said before it set off. Measured on a G6 on 2026-12-18:
    ``shift_state`` went P -> D -> P four times over two drives, with the GPS
    and speed updating every 5 s, while Vehicle mode stayed "Standby" from
    2026-12-12 throughout.

    The gear block is refreshed by those partials, so it decides when the two
    disagree: a gear other than P is Driving, and a held "Driving" with the gear
    back in P is Standby (the car is on, in P). Otherwise the reported mode
    stands. Unreadable values give None, never a guess.
    """
    content = state.get("msg_content") if isinstance(state, dict) else None
    instant = content.get("instant") if isinstance(content, dict) else None
    raw_mode = _as_float(_dig(instant, ("ext", "vehicleMode")))
    mode = _VEHICLE_MODE_LABELS.get(int(raw_mode)) if raw_mode is not None else None
    gear = read_gear(_dig(instant, ("drive", "shift_state")))
    # An unknown value is not a gear, so it leaves the reported mode alone.
    if gear in ("D", "R", "N"):
        return _VEHICLE_MODE_LABELS[VEHICLE_MODE_DRIVING]
    if gear in ("P", GEAR_CODE_3) and mode == _VEHICLE_MODE_LABELS[VEHICLE_MODE_DRIVING]:
        return _VEHICLE_MODE_LABELS[1]
    return mode

