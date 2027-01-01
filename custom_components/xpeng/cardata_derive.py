"""Turn XPENG telemetry into samples, trips, charges and day rollups.

This is the arithmetic half of the local datastore, and it is deliberately pure:
no Home Assistant import, no clock, no I/O. The recorder feeds it dictionaries
and a timezone, and the tests feed it hand-written frames.

What the numbers can and cannot be
----------------------------------
``cardata_samples`` records what the integration actually received, throttled:
about one row per 30 s while driving, 60 s while charging and 15 min parked.
That is enough to segment a drive by "moved for a while", but it is **not** the
1 Hz CAN export the cloud app renders. Three consequences are stated in the UI
rather than papered over:

* **Trip energy is a state-of-charge estimate** - ``(soc_start - soc_end) * pack
  kWh`` when the pack size is known - not an integration of motor power. XPENG
  does not report drive power to this integration, so claiming more would be
  inventing it.
* **Trip distance prefers the odometer.** Only when both ends are missing does it
  fall back to integrating speed, which under-reads a sampled drive.
* **A charge's energy is the same SoC estimate**, cross-checked against the
  charger power the car did report. When the two disagree by more than
  ``CHARGE_ENERGY_TOLERANCE`` the larger is kept and the row is flagged
  ``estimated``; a charge that never reported power is an estimate by definition.

Segmentation rules
------------------
A trip is a run of moving samples; two runs separated by less than
``TRIP_GAP_SECONDS`` are one trip because a red light is not the end of a drive.
A sample also counts as moving when the odometer advanced since the previous one,
so a drive seen only through REST polling (speed 0, gear P, the odometer in
5-minute steps - issue #48) is still a trip.
A charge is a run of charging samples, merged across the same kind of gap: a
cloud hiccup or a brief power dip is not a second session.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

#: Speed at or above this counts as moving. Below it the car may still be
#: rolling in traffic, but at 30 s sampling a lower floor turns every creep into
#: a trip start.
MOVING_SPEED_KMH = 3.0

#: Odometer advance that proves movement even when the speed field is absent
#: (the REST fallback carries no speed at all).
MOVING_ODOMETER_KM = 0.2

#: A "moving" sample whose odometer is reported and has not advanced for this
#: long is not evidence of motion (issue #54): the speed and gear are a stale
#: drive block inherited from an older frame. At the 3 km/h moving floor the
#: odometer (whole kilometres) shows a step within 20 minutes, so 45 minutes
#: without one is a stall, not a slow drive.
MOVING_WITHOUT_ODOMETER_SECONDS = 45 * 60

#: Two moving runs closer than this are one trip.
TRIP_GAP_SECONDS = 600

#: A trip shorter than either bound is noise, not a drive.
MIN_TRIP_SECONDS = 90
MIN_TRIP_KM = 0.3

#: Two charging runs closer than this are one session.
CHARGE_GAP_SECONDS = 900

#: Trailing window used to turn a quantized SoC step into power for an
#: unmeasured charge point (issue #87). A single 1 % step arriving 1-2 s after
#: the previous one is a queued report, not a 2,880 kW charge; averaging the
#: SoC change over 60 s gives the rate the battery actually gained.
CHARGE_CURVE_WINDOW_SECONDS = 60

#: A speed-only trip is integrated only across gaps this short (issue #80).
#: While driving the recorder stores a row every 30 s; a 10-minute hole in the
#: telemetry is not evidence that the car held its last speed across it.
SPEED_FALLBACK_MAX_SECONDS = 300

#: Below this a charge is a top-up blip, matching the integration's own floor.
MIN_CHARGE_KWH = 0.3

#: Fraction of a live charge whose charging power must be observed for the
#: power integral to corroborate the SoC-derived energy (issue #74). Below this
#: the row stays flagged estimated: the SoC figure is still the energy, but the
#: power cross-check did not cover the whole session.
CHARGE_POWER_MIN_COVERAGE = 0.9

#: A charge seen only through rising SoC (no charging flag, no power) must last
#: at least this long - a 1 % step a few seconds apart is a rounding wobble, not
#: a charging session (issue #54: three 0.8 kWh, 0-minute "charges" while
#: driving). Real REST-only sessions are tens of minutes.
MIN_RISE_CHARGE_SECONDS = 300

#: Peak charger power above this means DC fast charging. Fleet AC tops out at
#: 11 kW, so the margin is wide on purpose.
DC_PEAK_KW = 20.0

#: How far the power integral may differ from the SoC estimate before the row is
#: marked estimated. Charger losses and a coarse SoC make a few percent normal.
CHARGE_ENERGY_TOLERANCE = 0.15

#: Tolerances for matching the car's last-charge statistics block to a session
#: (issue #65). The old max(8 km, 15 %) range window let the previous charge
#: (341 km added) through on a 303 km charge, and max(300 s, 25 %) on
#: chargeTime let 15.2 min through on a 17.8 min session.
CAR_CHARGE_RANGE_KM = 5.0
CAR_CHARGE_RANGE_RATIO = 0.08
CAR_CHARGE_TIME_SECONDS = 60.0
CAR_CHARGE_TIME_RATIO = 0.10

#: Downsampling for stored track and taper points: one point per minute plus the
#: last one. A 30 s sample cadence already bounds this, but a 1 Hz burst (a
#: command response) must not turn one trip into ten thousand rows.
POINT_INTERVAL_SECONDS = 60

#: CAN sentinel values that reach here as readings. Same rule as the export
#: parser: absence is never clamped into a plausible number.
SENTINEL_SPEED_KMH = 250.0
SENTINEL_SOC = 255.0
SENTINEL_RANGE_KM = 1600.0

#: Charge power below this is not charging, mirroring ``binary_sensor.charging``.
CHARGING_POWER_FLOOR_KW = 0.2

CHARGING_STATE_DISCONNECTED = 0
CHARGING_STATE_CHARGING = 2
CHARGING_STATES_PLUGGED = (1, 2, 3)

SHIFT_BY_CODE = {0: "N", 1: "D", 2: "R", 3: "P", 4: "P"}


# ── readers ─────────────────────────────────────────────────


def _number(value: Any) -> float | None:
    """A finite float, or None. Booleans are not measurements."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _dig(data: Any, *path: str) -> Any:
    node = data
    for key in path:
        if not isinstance(node, Mapping) or key not in node:
            return None
        node = node[key]
    return node


def _section(content: Mapping[str, Any], kind: str, name: str) -> Mapping[str, Any]:
    """One named section, from either wire shape.

    The MQTT payload nests sections under ``instant``/``interval``; the REST
    widget returns the same names at the top level. The integration's cache can
    hold either, so every reader goes through here instead of assuming one.
    """
    nested = _dig(content, kind, name)
    if isinstance(nested, Mapping):
        return nested
    direct = content.get(name)
    return direct if isinstance(direct, Mapping) else {}


def _valid_soc(value: Any) -> float | None:
    soc = _number(value)
    if soc is None or soc < 0 or soc >= SENTINEL_SOC:
        return None
    return soc


def _valid_speed(value: Any) -> float | None:
    speed = _number(value)
    if speed is None or speed < 0 or speed >= SENTINEL_SPEED_KMH:
        return None
    return speed


def _valid_range(value: Any) -> float | None:
    distance = _number(value)
    if distance is None or distance < 0 or distance >= SENTINEL_RANGE_KM:
        return None
    return distance


def _position(lat: Any, lon: Any) -> tuple[float | None, float | None]:
    """Coordinates, or (None, None). 0/0 is null island, not a fix."""
    latitude, longitude = _number(lat), _number(lon)
    if latitude is None or longitude is None:
        return None, None
    if latitude == 0 and longitude == 0:
        return None, None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None, None
    return latitude, longitude


def _on(value: Any) -> int | None:
    """A switch reading as 1/0, or None when the frame did not say.

    A missing field is not an "off": the parked-drain analysis counts exposure
    only over the intervals a signal was actually reported, and a store that
    treats silence as off would credit every earlier car with "X-Guard off".
    """
    number = _number(value)
    if number is None:
        return None
    return 1 if number > 0 else 0


def _any_on(*values: int | None) -> int | None:
    """OR over readings, ignoring the ones that were not reported."""
    known = [value for value in values if value is not None]
    if not known:
        return None
    return 1 if any(value == 1 for value in known) else 0


def cable_state(charge: Mapping[str, Any]) -> bool | None:
    """Whether a connector is in the port, or None when the frame did not say.

    A REST widget merge (or an energy-only partial) carries the last pushed
    ``interval.charge.power`` that it did not report itself. Only a fresh
    explicit charge state, cable field, or fresh power may prove charging or
    plugged state (issue #79); silence is unknown, not "off".
    """
    state = _number(charge.get("charging_state"))
    if state is not None and int(state) in CHARGING_STATES_PLUGGED:
        return True
    gun = _number(charge.get("charge_gun_status"))
    connector = _number(charge.get("charge_connector_status"))
    if gun is None and connector is None:
        slow = _number(charge.get("slow_charge_port_status"))
        if slow is None:
            # A readable charging_state below the plugged set is a real "not
            # plugged/charging" report. With no state either, nothing was said.
            return False if state is not None else None
        return slow == 2
    if gun is not None and gun != 0:
        return True
    return connector in (1, 2, 3, 4, 5, 6)


def cable_attached(charge: Mapping[str, Any]) -> bool:
    """Whether a connector is in the port, by the integration's own rule."""
    return bool(cable_state(charge))


#: Fields a sample only knows when its frame carried a drive block (issue #54).
#: The speed, gear and position live in ``interval.drive`` / ``instant.drive``;
#: a REST widget merge overlays the widget's sections on the *last* state, so
#: they are whatever the car pushed before the fan-out went quiet. Recorded as
#: fresh, a stale "D" and a stale speed kept a parked afternoon as one
#: continuous drive (12:42-14:08 + 23:11-00:23 -> one 11h 45m trip, 2026-12-20).
#: The charger power in ``interval.charge`` is the same: the widget has no power.
DRIVE_BLOCK_FIELDS: tuple[str, ...] = (
    "speed_kmh", "shift", "lat", "lon", "heading", "power_kw",
)


def normalize_sample(
    state: Any, *, vin: str, ts: int, source: str = "mqtt",
    drive_fresh: bool = True,
) -> dict[str, Any] | None:
    """One telemetry row from a coordinator state, or None when it has nothing.

    A frame that carries no usable reading is not a sample: storing it would
    invent a parked instant between two real ones and split the trip it sits in.

    ``drive_fresh`` is false when the state is a REST fallback merge, or a
    partial frame that carried no drive block of its own (``has_drive_data``).
    Those rows must not pass on the drive block they inherited from an older
    frame - see ``DRIVE_BLOCK_FIELDS``. The odometer, SoC and range still count:
    the odometer is how a polled drive is seen.
    """
    if not isinstance(state, Mapping):
        return None
    content: Mapping[str, Any] = state.get("msg_content") if isinstance(
        state.get("msg_content"), Mapping
    ) else state

    charge = _section(content, "instant", "charge")
    drive = _section(content, "instant", "drive")
    interval_drive = _section(content, "interval", "drive")
    interval_charge = _section(content, "interval", "charge")
    odometer = _section(content, "instant", "odometer")
    ext = _section(content, "instant", "ext")
    hvac = _section(content, "instant", "hvac")
    tpms = _section(content, "instant", "tpms")
    charge_stats = _section(content, "instant", "chargeStatistics")
    trunk = _section(content, "instant", "trunkPower")
    seat = _section(content, "instant", "seat")
    steer = _section(content, "instant", "steerWheel")

    soc = _valid_soc(charge.get("battery_soc"))
    odometer_km = _number(odometer.get("total_mileage"))
    speed = _valid_speed(interval_drive.get("speed"))
    power = _number(interval_charge.get("power"))
    charging_state = _number(charge.get("charging_state"))
    if not drive_fresh:
        # Issue #79: interval.charge is part of the inherited drive block (a
        # REST widget has no power, and a partial without its own drive block
        # did not report it). It may say nothing about charging now.
        power = None

    charging: bool | None
    if charging_state is not None:
        charging = int(charging_state) == CHARGING_STATE_CHARGING
    elif power is not None:
        charging = power > CHARGING_POWER_FLOOR_KW
    else:
        charging = None
    if power is not None and power > CHARGING_POWER_FLOOR_KW:
        charging = True
    cable = cable_state(charge)
    if cable is None:
        plugged: bool | None = bool(charging) if charging is not None else None
    else:
        plugged = bool(cable or charging)

    shift_code = _number(drive.get("shift_state"))
    shift = SHIFT_BY_CODE.get(int(shift_code)) if shift_code is not None else None
    if shift is None and _number(ext.get("vehicleMode")) == 2:
        shift = "D"

    latitude, longitude = _position(
        interval_drive.get("latitude"), interval_drive.get("longitude")
    )

    # The parked-drain causes. Each is tri-state: on, off, or not reported. X-Guard
    # and the 12 V socket are the two the owner can leave running without noticing;
    # climate and battery preheating are the seasonal ones.
    xguard = _on(ext.get("soldier_camera_status"))
    trunk_power = _on(trunk.get("powerSwitch"))
    quick_cool = _on(hvac.get("hvac_quick_cool_mode"))
    quick_warm = _on(hvac.get("hvac_quick_warm_mode"))
    hvac_flag = _any_on(
        _on(hvac.get("hvac_on")),
        quick_cool,
        quick_warm,
        _on(seat.get("driver_seat_heat")),
        _on(seat.get("passenger_seat_heat")),
        _on(seat.get("left_rear_seat_heat")),
        _on(seat.get("right_rear_seat_heat")),
        _on(steer.get("steering_wheel_heat")),
    )
    hvac_kind = "cool" if quick_cool == 1 else "heat" if quick_warm == 1 else None
    keep_warm = _on(charge.get("battery_keep_warm_status"))

    row = {
        "vin": vin,
        "ts": int(ts),
        "soc": soc,
        "range_km": _valid_range(odometer.get("avalible_driving_distance")),
        "odometer_km": odometer_km,
        "speed_kmh": speed,
        "power_kw": power,
        "lat": latitude,
        "lon": longitude,
        "heading": _number(interval_drive.get("angle")),
        "charging": None if charging is None else (1 if charging else 0),
        "plugged": None if plugged is None else (1 if plugged else 0),
        "shift": shift,
        "xguard": xguard,
        "trunk_power": trunk_power,
        "hvac": hvac_flag,
        "hvac_kind": hvac_kind,
        "keep_warm": keep_warm,
        "cabin_c": _number(hvac.get("hvac_inner_temp_float")),
        "outside_c": None,
        "tyre_fl": _number(tpms.get("tpms_pressure_fl")),
        "tyre_fr": _number(tpms.get("tpms_pressure_fr")),
        "tyre_rl": _number(tpms.get("tpms_pressure_rl")),
        "tyre_rr": _number(tpms.get("tpms_pressure_rr")),
        # The car's summary of its last completed charge. It is the only
        # charging figure available when the car is being polled over REST and
        # reports rising SoC without a charge flag or charger power.
        "charge_usage_kwh": _number(charge_stats.get("usageElectricity")),
        "charge_added_range_km": _number(charge_stats.get("addedRange")),
        "charge_time_ms": _number(charge_stats.get("chargeTime")),
        "source": source,
    }
    if not drive_fresh:
        for key in DRIVE_BLOCK_FIELDS:
            row[key] = None
    # A frame with no reading beyond its timestamp is not worth a row.
    readings = (
        row["soc"], row["range_km"], row["odometer_km"], row["speed_kmh"],
        row["power_kw"], row["lat"], row["cabin_c"],
    )
    if all(value is None for value in readings):
        return None
    return row


# ── throttling ──────────────────────────────────────────────


def is_moving(sample: Mapping[str, Any]) -> bool:
    speed = _number(sample.get("speed_kmh"))
    if speed is not None and speed >= MOVING_SPEED_KMH:
        return True
    return sample.get("shift") in ("D", "R", "N")


def odometer_advanced(
    previous: Mapping[str, Any] | None, current: Mapping[str, Any]
) -> bool:
    """Whether the odometer moved forward between two samples.

    A drive the push stream never described is still a drive: when the fan-out
    is wedged the REST fallback delivers the odometer every few minutes, with no
    speed and the gear left at P. ``is_moving`` cannot see that, and issue #48
    (2026-12-15) is what it cost: 308 km on the odometer against 91 km of trips.
    An advance of at least ``MOVING_ODOMETER_KM`` between two samples is the
    same odometer evidence the integration already trusts for the watchdog
    (``drive_evidence.rest_motion_evidence``).

    Both sides must be known, the step must be forward, and a charging sample
    is never a drive. A tiny step is not used: the odometer is whole kilometres.
    """
    if (
        previous is None
        or previous.get("charging")
        or current.get("charging")
    ):
        return False
    before = _number(previous.get("odometer_km"))
    after = _number(current.get("odometer_km"))
    if before is None or after is None:
        return False
    return after - before >= MOVING_ODOMETER_KM


#: The highest average speed (km/h) at which an odometer jump between samples
#: can still be a car's speed - anything faster is an odometer catch-up, not a
#: drive. See ``_odometer_anchor``.
MAX_IMPLIED_SPEED_KMH = 250.0


def _odometer_anchor(
    anchor: Mapping[str, Any] | None,
    current: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    """The sample where the starting odometer was last really read.

    issue #54 (25-27 Dec): a 145 km trip was timed from 12:59 - a sample after
    the data gap - while its odometer (15 911) had been read at 12:11:45: the
    car drove away during the gap and the 76 km caught up at 13:02:40. Every
    sample after 12:11:45 kept carrying that reading, so the first sample after
    the gap was not where the odometer was actually seen. ``anchor`` is the
    sample where the odometer value last *changed*: when the jump from there to
    ``current`` implies a car-like average (3-250 km/h), the trip starts there -
    the point the distance is counted from. An overnight park ending with a
    1 km step implies 0.08 km/h and does not qualify; neither does a jump
    faster than any car after a short stale patch.
    """
    if anchor is None:
        return None
    gap = int(current["ts"]) - int(anchor["ts"])
    if gap <= 0:
        return None
    odo_anchor = _number(anchor.get("odometer_km"))
    odo_current = _number(current.get("odometer_km"))
    if odo_anchor is None or odo_current is None:
        return None
    jump = odo_current - odo_anchor
    if jump <= 0:
        return None
    implied = jump / (gap / 3600.0)
    if implied < MOVING_SPEED_KMH or implied > MAX_IMPLIED_SPEED_KMH:
        return None
    return anchor


def activity(sample: Mapping[str, Any]) -> str:
    """``driving``, ``charging`` or ``parked``, for the sampling cadence."""
    if is_moving(sample):
        return "driving"
    if sample.get("charging"):
        return "charging"
    return "parked"


#: Seconds between stored rows, by activity. Driving is the only state where
#: 30 s matters (a trip's shape); a parked car changes so little that 15 min is
#: already generous.
SAMPLE_INTERVAL_SECONDS = {"driving": 30, "charging": 60, "parked": 900}

# ── parked drain ────────────────────────────────────────────

#: The cause signals a parked sample can carry. All are tri-state: 1 on, 0 off,
#: NULL "the frame did not say".
PARKED_FLAGS: tuple[str, ...] = ("xguard", "trunk_power", "hvac", "keep_warm")

#: A stop shorter than this is a coffee break, not a park worth a row in the log.
PARKED_MIN_SECONDS = 30 * 60

#: Only a long park gives a rate that survives whole-percent charge reporting.
#: At 15 min sampling a 1 % step over 30 min reads as 2 %/h; over 4 h it reads
#: as 0.25 %/h, which is the order of the standby drain being measured.
PARKED_ATTRIBUTION_SECONDS = 4 * 3600

#: The coordinator's own plausibility cap: a parked G6 loses at most ~2 %/h even
#: with X-Guard recording, so a faster drop over a long gap means a drive the
#: push stream never described. Such an episode is shown but left out of rates.
PARKED_MAX_RATE_PCT_PER_H = 3.0
PARKED_MAX_STEP_PCT = 12.0

#: A wake is a *full state* after this much quiet. A parked car answering a
#: passive query with a stub never reaches the store at all - the MQTT client
#: drops it before the coordinator - so all this gap has to separate is "the car
#: was asleep" from "the car was still busy talking". Partials do not count as
#: wakes: the car sends them while it is already awake, and counting them would
#: turn one wake into a dozen.
WAKE_GAP_SECONDS = 600

#: A full state this soon after one of *this integration's* force-uploads is
#: attributed to that request. A passive query does not qualify: it does not wake
#: a sleeping car, it only asks.
WAKE_ATTRIBUTION_SECONDS = 300

#: How recent a stub has to be for it to stand in for the quiet gap. A stub is
#: the sleeping car's "nothing new", so a full state a minute later is a wake
#: even though the clock since the last frame is short - which is exactly the
#: case a manual wake produces (query, stub, force-upload, full state).
WAKE_STUB_SECONDS = 900

#: One wake per window. A force-upload burst can produce several full states a
#: few minutes apart; they are one wake, not three.
WAKE_COOLDOWN_SECONDS = 900


def wake_row(
    previous_frame_ts: int | None,
    frame_ts: int,
    sample: Mapping[str, Any],
    *,
    kind: str | None,
    frame_bytes: int | None = None,
    mode: float | None = None,
    query_kind: str | None = None,
    query_at: int | None = None,
    since_stub: float | None = None,
    previous_wake_ts: int | None = None,
) -> dict[str, Any] | None:
    """One wake row for a frame, or None when the frame does not prove a wake.

    The evidence is a full state after at least ``WAKE_GAP_SECONDS`` of silence,
    where the silence is measured from the previous *full* state: a wake begins
    with a short ack (a 283 B partial) about a second before the full state, and
    that ack must not shrink the gap to nothing. A recent stub stands in for the
    silence, because it is a sleeping car's answer. Everything else is a partial
    (the car was already awake) or a moving/charging car, which is not parked.

    ``source`` is the useful half: a full state that follows a force-upload this
    integration sent is a wake we asked for, and one that does not is the car
    waking on its own (the app, the key, a 12 V top-up, a scheduled task).
    """
    if kind != "full":
        return None
    if not is_parked_sample(sample):
        return None
    if previous_frame_ts is None:
        return None
    gap = int(frame_ts) - int(previous_frame_ts)
    # A stub is a sleeping car answering "nothing new"; the full state after it
    # is a wake even when the last frame was only a minute ago.
    stub_recent = since_stub is not None and since_stub <= WAKE_STUB_SECONDS
    if gap < WAKE_GAP_SECONDS and not stub_recent:
        return None
    if (
        previous_wake_ts is not None
        and int(frame_ts) - int(previous_wake_ts) < WAKE_COOLDOWN_SECONDS
    ):
        return None
    integration = (
        query_kind == "force_upload"
        and query_at is not None
        and 0 <= int(frame_ts) - int(query_at) <= WAKE_ATTRIBUTION_SECONDS
    )
    soc = _number(sample.get("soc"))
    return {
        "vin": sample.get("vin"),
        "ts": int(frame_ts),
        "kind": kind,
        "bytes": None if frame_bytes is None else int(frame_bytes),
        "soc": soc,
        "mode": _number(mode),
        "source": "integration" if integration else "car",
        "query_kind": query_kind,
        "gap_s": gap,
    }


def should_store(
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    last_stored_ts: int | None,
) -> bool:
    """Whether *current* earns a row, given the last row already stored.

    The rules, in order:

    1. the first sample always;
    2. any activity transition (parked -> charging, driving -> parked);
    3. a state-of-charge step of at least 1% (a charge that is trickling);
    4. an odometer step of at least 1 km (a drive whose speed block is missing);
    5. the activity's cadence has elapsed.
    """
    if previous is None or last_stored_ts is None:
        return True
    if activity(previous) != activity(current):
        return True
    previous_soc, soc = _number(previous.get("soc")), _number(current.get("soc"))
    if previous_soc is not None and soc is not None and abs(soc - previous_soc) >= 1:
        return True
    previous_odo = _number(previous.get("odometer_km"))
    odo = _number(current.get("odometer_km"))
    if previous_odo is not None and odo is not None and abs(odo - previous_odo) >= 1:
        return True
    # A newly completed charge rewrites these; store the frame so the session
    # that just ended can fall back to the statistics block when it has neither
    # a state-of-charge nor a power estimate (issue #65), and the sensors update.
    for key in ("charge_usage_kwh", "charge_added_range_km"):
        before, after = _number(previous.get(key)), _number(current.get(key))
        if before != after:
            return True
    interval = SAMPLE_INTERVAL_SECONDS[activity(current)]
    return int(current["ts"]) - int(last_stored_ts) >= interval


def is_parked_sample(sample: Mapping[str, Any]) -> bool:
    """Whether one sample can start or continue a parked episode.

    Deliberately conservative: charging, a cable in the port, or drive evidence
    (speed or a non-P gear) all disqualify it. A REST widget sample carries no
    gear or speed, so it counts as parked - it is the only reading a sleeping
    car gives, and a drive the widget catches mid-way is rare enough that the
    episode's own rate check catches the damage.
    """
    if sample.get("charging"):
        return False
    if sample.get("plugged"):
        return False
    speed = _number(sample.get("speed_kmh"))
    if speed is not None and speed >= MOVING_SPEED_KMH:
        return False
    return sample.get("shift") not in ("D", "R", "N")


def _flag_exposure(
    rows: Sequence[Mapping[str, Any]], key: str
) -> tuple[float, float]:
    """Seconds a flag was on, and seconds it was reported, over consecutive rows.

    The interval between two samples is attributed to the *later* sample: a
    change is observed at the first reading that shows it, never before. A
    sample that does not report the flag contributes to neither total.
    """
    on = 0.0
    known = 0.0
    for previous, current in zip(rows, rows[1:]):
        dt = int(current.get("ts") or 0) - int(previous.get("ts") or 0)
        if dt <= 0:
            continue
        value = _number(current.get(key))
        if value is None:
            continue
        known += dt
        if value > 0:
            on += dt
    return on, known


def _cabin_stats(rows: Sequence[Mapping[str, Any]]) -> tuple[float | None, float | None]:
    values = [value for value in (_number(row.get("cabin_c")) for row in rows)
              if value is not None]
    if not values:
        return None, None
    return max(values), round(sum(values) / len(values), 1)


def _kind_time(rows: Sequence[Mapping[str, Any]]) -> str | None:
    """The quick mode that ran longest during the episode, if any."""
    totals: dict[str, float] = {}
    for previous, current in zip(rows, rows[1:]):
        kind = current.get("hvac_kind")
        if kind not in ("cool", "heat"):
            continue
        dt = int(current.get("ts") or 0) - int(previous.get("ts") or 0)
        if dt > 0:
            totals[kind] = totals.get(kind, 0.0) + dt
    if not totals:
        return None
    return max(totals, key=totals.get)


def _charge_spans(
    samples: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int]]:
    """The time span of each charging run, from the charge rule's own evidence.

    A charge shows itself by the car's charging flag or by a stationary
    SoC/range rise since the previous sample (a charge seen only over REST).
    Unlike ``segment_charges`` there is no energy threshold here - the parked
    episodes only need to know which samples were not a park. The samples
    between two evidence samples are inside the span, so membership is by time.
    """
    spans: list[tuple[int, int]] = []
    start: int | None = None
    last = 0
    for index, sample in enumerate(samples):
        ts = int(sample["ts"])
        previous = samples[index - 1] if index > 0 else None
        evidence = bool(sample.get("charging")) or _charge_rise(sample, previous)
        if evidence:
            if start is not None and ts - last > CHARGE_GAP_SECONDS:
                spans.append((start, last))
                start = None
            if start is None:
                start = ts
            last = ts
        elif start is not None:
            if is_moving(sample) or ts - last > CHARGE_GAP_SECONDS:
                spans.append((start, last))
                start = None
    if start is not None:
        spans.append((start, last))
    return spans


def segment_parked(
    samples: Sequence[Mapping[str, Any]],
    *,
    capacity_kwh: float | None = None,
    wakes: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Split ordered samples into parked episodes with their drain and causes.

    An episode is a run of parked samples. Gaps inside the run are kept: a car
    that stops reporting for six hours is asleep, not moving, and its charge
    still falls. A drive or a charge in between ends the run. The drain is the
    state-of-charge difference between the first and last sample that reported
    one - an estimate, because XPENG reports charge in whole percent - and the
    per-flag exposure is computed only over intervals where that flag was
    actually reported, so an older frame's silence never counts as "off".

    ``wakes`` are the full-state wake rows for the same window; each episode gets
    the ones inside it, split by whether this integration asked for the wake.
    """
    episodes: list[dict[str, Any]] = []
    run: list[Mapping[str, Any]] = []

    def flush() -> None:
        if not run:
            return
        rows = list(run)
        run.clear()
        known = [row for row in rows if _number(row.get("soc")) is not None]
        if len(known) < 2:
            return
        started, ended = int(known[0]["ts"]), int(known[-1]["ts"])
        seconds = ended - started
        if seconds < PARKED_MIN_SECONDS:
            return
        window = [row for row in rows if started <= int(row["ts"]) <= ended]
        soc_start = _number(known[0].get("soc"))
        soc_end = _number(known[-1].get("soc"))
        drop = max(0.0, (soc_start or 0.0) - (soc_end or 0.0))
        hours = seconds / 3600
        rate = drop / hours if hours > 0 else 0.0
        drain_kwh = None
        if capacity_kwh:
            drain_kwh = round(drop / 100.0 * capacity_kwh, 3)
        flags: dict[str, dict[str, Any]] = {}
        for key in PARKED_FLAGS:
            on, observed = _flag_exposure(window, key)
            flags[key] = {
                "seconds": int(on),
                "observed_s": int(observed),
                "on_share": round(on / observed, 3) if observed > 0 else None,
            }
        cabin_max, cabin_mean = _cabin_stats(window)
        inside = [
            wake for wake in wakes
            if started <= int(wake.get("ts") or 0) <= ended
        ]
        episodes.append({
            "id": f"park:{known[0].get('vin')}:{started}",
            "vin": known[0].get("vin"),
            "started_at": started,
            "ended_at": ended,
            "seconds": seconds,
            "soc_start": soc_start,
            "soc_end": soc_end,
            "drain_pct": round(drop, 2),
            "drain_kwh": drain_kwh,
            "rate_pct_per_h": round(rate, 3),
            "rate_kwh_per_h": (
                round(rate / 100.0 * capacity_kwh, 3) if capacity_kwh else None
            ),
            "rate_pct_per_day": round(rate * 24, 2),
            "rate_kwh_per_day": (
                round(rate / 100.0 * capacity_kwh * 24, 2) if capacity_kwh else None
            ),
            "plausible": (
                drop <= PARKED_MAX_STEP_PCT
                and rate <= PARKED_MAX_RATE_PCT_PER_H
            ),
            "grade": "long" if seconds >= PARKED_ATTRIBUTION_SECONDS else "short",
            "cabin_max_c": None if cabin_max is None else round(cabin_max, 1),
            "cabin_mean_c": cabin_mean,
            "hvac_kind": _kind_time(window),
            "flags": flags,
            "samples": len(window),
            "wakes": len(inside),
            "wakes_integration": sum(
                1 for wake in inside if wake.get("source") == "integration"
            ),
            "wake_times": [int(wake["ts"]) for wake in inside],
        })

    # Issue #54: a polled stretch has no speed or gear (issue #48 leaves them
    # empty for a REST merge), so ``is_parked_sample`` called it parked while
    # the odometer was moving - a drive's tail stayed inside the park episode
    # (68 h across the 20 Dec night, 6.4 kWh of "parked" drain). An odometer
    # advance is movement, and a REST-only charge (no charging flag, SoC or
    # range rising) is a charge, not a park.
    spans = _charge_spans(samples)
    span_index = 0
    previous: Mapping[str, Any] | None = None
    for sample in samples:
        ts = int(sample.get("ts") or 0)
        while span_index < len(spans) and ts > spans[span_index][1]:
            span_index += 1
        charging = (
            span_index < len(spans)
            and spans[span_index][0] <= ts <= spans[span_index][1]
        )
        parked = (
            is_parked_sample(sample)
            and not charging
            and not odometer_advanced(previous, sample)
        )
        if parked:
            run.append(sample)
        else:
            flush()
        previous = sample
    flush()
    return episodes


# ── trips ───────────────────────────────────────────────────


def _soc_energy(
    soc_start: float | None, soc_end: float | None, capacity_kwh: float | None
) -> float | None:
    """Pack energy implied by a state-of-charge change, in kWh."""
    if soc_start is None or soc_end is None or capacity_kwh is None:
        return None
    delta = soc_start - soc_end
    if delta <= 0:
        return 0.0
    return round(delta / 100.0 * capacity_kwh, 3)


def _downsample(
    rows: Sequence[Mapping[str, Any]], key: str
) -> list[dict[str, Any]]:
    """Every minute plus the last row, for a stored track or taper."""
    if not rows:
        return []
    kept: list[dict[str, Any]] = []
    last_ts = None
    for row in rows:
        ts = row.get("ts")
        if ts is None:
            continue
        if last_ts is None or ts - last_ts >= POINT_INTERVAL_SECONDS:
            kept.append(dict(row))
            last_ts = ts
    if kept and kept[-1] is not rows[-1]:
        tail = dict(rows[-1])
        if kept[-1].get("ts") != tail.get("ts"):
            kept.append(tail)
    return kept


def _speed_distance(
    window: Sequence[Mapping[str, Any]],
) -> tuple[float, int]:
    """Distance and moving time from short intervals of observed speed (#80).

    Only an interval no longer than ``SPEED_FALLBACK_MAX_SECONDS`` whose two
    endpoints both report a valid speed and both look like motion counts. A
    long hole, an explicit stop, or an endpoint with no speed reading is not
    bridged or credited. The average of the two endpoint speeds is used, not
    the next sample's speed across the whole gap.
    """
    total = 0.0
    moving_s = 0
    for previous, current in zip(window, window[1:]):
        dt = int(current["ts"]) - int(previous["ts"])
        if dt <= 0 or dt > SPEED_FALLBACK_MAX_SECONDS:
            continue
        if previous.get("charging") or current.get("charging"):
            continue
        if not (is_moving(previous) and is_moving(current)):
            continue
        before = _number(previous.get("speed_kmh"))
        after = _number(current.get("speed_kmh"))
        if before is None or after is None:
            continue
        total += (before + after) / 2.0 * dt / 3600.0
        moving_s += dt
    return round(total, 3), moving_s


def _odometer_bridges_gap(
    previous: Mapping[str, Any], current: Mapping[str, Any]
) -> bool:
    """Whether the odometer supports one trip across a long observation gap.

    Issue #80: a network outage that hides a 21 km drive must not split the
    trip and lose that distance. An odometer advance implying a car-like
    average is evidence of travel across the gap; an unchanged reading, a
    missing odometer, or an impossible jump is not.
    """
    if previous.get("charging") or current.get("charging"):
        return False
    before = _number(previous.get("odometer_km"))
    after = _number(current.get("odometer_km"))
    if before is None or after is None:
        return False
    jump = after - before
    if jump < MOVING_ODOMETER_KM:
        return False
    dt = int(current["ts"]) - int(previous["ts"])
    if dt <= 0:
        return False
    implied = jump / (dt / 3600.0)
    return MOVING_SPEED_KMH <= implied <= MAX_IMPLIED_SPEED_KMH


def segment_trips(
    samples: Sequence[Mapping[str, Any]],
    *,
    capacity_kwh: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Split ordered samples into trips, with a downsampled track for each."""
    trips: list[dict[str, Any]] = []
    tracks: dict[str, list[dict[str, Any]]] = {}
    run: list[Mapping[str, Any]] = []
    # Odometer progress inside the open run (issue #54): the odometer of the
    # last sample that moved it, and when; reset with the run.
    run_odo: float | None = None
    run_odo_ts: int | None = None

    def flush() -> None:
        nonlocal run_odo, run_odo_ts
        if not run:
            return
        rows = list(run)
        run.clear()
        run_odo = None
        run_odo_ts = None
        if len(rows) < 2:
            return
        started, ended = int(rows[0]["ts"]), int(rows[-1]["ts"])
        duration = ended - started
        # Every observation between the run's ends - including a parked sample
        # the run does not keep - is a boundary for distance/time arithmetic.
        window = [
            sample for sample in samples
            if started <= int(sample["ts"]) <= ended
        ]
        odometers = [_number(r.get("odometer_km")) for r in rows]
        known = [value for value in odometers if value is not None]
        odometer_distance: float | None = None
        if len(known) >= 2:
            odometer_distance = round(known[-1] - known[0], 3)
            if odometer_distance < 0:
                odometer_distance = 0.0
        if odometer_distance is not None:
            # Both ends were observed. The odometer either shows travel or
            # confirms (to its whole-km resolution) that there was none; in
            # neither case may a speed sample invent distance over the run
            # (issue #80 - the 600 s / unchanged-odometer reproduction).
            distance = odometer_distance
            speed_moving_s = 0
        else:
            distance, speed_moving_s = _speed_distance(window)
        if duration < MIN_TRIP_SECONDS or distance < MIN_TRIP_KM:
            return

        if odometer_distance is not None:
            # Odometer-backed run: its moving samples are the ones that carried
            # the evidence (including an anchor before a #54 gap), so the time
            # between them is what the odometer supports. A speed-only trip
            # instead uses the bounded, both-ends-moving intervals above.
            moving_s = 0
            for previous, current in zip(rows, rows[1:]):
                speed = _number(current.get("speed_kmh"))
                if (
                    (speed is not None and speed >= MOVING_SPEED_KMH)
                    or odometer_advanced(previous, current)
                ):
                    if not current.get("charging"):
                        moving_s += int(current["ts"]) - int(previous["ts"])
        else:
            moving_s = speed_moving_s

        soc_start = next((_number(r.get("soc")) for r in rows if _number(r.get("soc")) is not None), None)
        soc_end = next((_number(r.get("soc")) for r in reversed(rows) if _number(r.get("soc")) is not None), None)
        energy = _soc_energy(soc_start, soc_end, capacity_kwh)

        speeds = [s for s in (_number(r.get("speed_kmh")) for r in rows) if s is not None]
        start_fix = next(((r.get("lat"), r.get("lon")) for r in rows if r.get("lat") is not None), (None, None))
        end_fix = next(((r.get("lat"), r.get("lon")) for r in reversed(rows) if r.get("lat") is not None), (None, None))
        trip_id = f"trip:{rows[0].get('vin')}:{started}"
        trips.append({
            "id": trip_id,
            "vin": rows[0].get("vin"),
            "started_at": started,
            "ended_at": ended,
            "distance_km": distance,
            "duration_s": duration,
            "moving_s": moving_s,
            "energy_kwh": energy,
            "soc_start": soc_start,
            "soc_end": soc_end,
            "odometer_start": known[0] if known else None,
            "odometer_end": known[-1] if known else None,
            "max_speed_kmh": max(speeds) if speeds else None,
            "avg_speed_kmh": (
                round(distance / (moving_s / 3600), 1) if moving_s > 60 else None
            ),
            "start_lat": start_fix[0],
            "start_lon": start_fix[1],
            "end_lat": end_fix[0],
            "end_lon": end_fix[1],
            "points": len(_downsample(rows, "track")),
        })
        tracks[trip_id] = [
            {
                "ts": row.get("ts"),
                "lat": row.get("lat"),
                "lon": row.get("lon"),
                "speed_kmh": row.get("speed_kmh"),
                "soc": row.get("soc"),
            }
            for row in _downsample(rows, "track")
        ]

    previous: Mapping[str, Any] | None = None
    # The sample where the odometer value last changed: the point its current
    # reading was really seen (issue #54).
    odo_seen: float | None = None
    odo_anchor: Mapping[str, Any] | None = None
    # When the car last showed a charge (charging flag, or a stationary SoC /
    # range rise - the charge rule's evidence). An odometer anchor may not
    # reach back past it: the car was charging, not driving, in that gap (#54).
    charge_ts: int | None = None
    # Set when a "moving" sample turned out to be a stale drive block: motion
    # by gear or speed is trusted again only once the odometer advances.
    suspicious = False
    for sample in samples:
        ts = int(sample["ts"])
        odo = _number(sample.get("odometer_km"))
        odo_changed = odo is not None and (odo_seen is None or odo != odo_seen)
        moving = is_moving(sample)
        advanced = odometer_advanced(previous, sample)
        anchored = False
        if bool(sample.get("charging")) or _charge_rise(sample, previous):
            charge_ts = ts
        if suspicious:
            if advanced:
                suspicious = False
            else:
                moving = False
        if not moving and advanced:
            # Issue #48: a polled drive. Speed and gear say parked, but the
            # odometer moved between the two samples - the car was driving and
            # the push stream never said so. Treat it as a moving sample, and
            # take the sample before it as the trip's start so the distance is
            # counted from where the odometer was. After a data gap that sample
            # may be carrying a stale odometer (issue #54): start where the
            # odometer was last really seen instead - see _odometer_anchor.
            moving = True
            if not run:
                # Issue #54 (28 Dec): the anchor must not reach back across a
                # charge - a 247 km trip started 3 hours before a 8 -> 88 %
                # charge because the odometer had not changed during it.
                anchor = _odometer_anchor(odo_anchor, sample)
                if (
                    anchor is not None
                    and charge_ts is not None
                    and int(anchor["ts"]) < charge_ts
                ):
                    anchor = None
                if anchor is None:
                    # The odometer-change anchor was too old or crossed a
                    # charge. The sample right before the advance is the other
                    # candidate: across a long gap the flush below drops it, but
                    # when the jump from it is a car-like average (a 1 km hop
                    # between two 15-minute parked samples, 3.75 km/h) it is the
                    # trip start (issue #54, 23 Dec 18:14).
                    anchor = _odometer_anchor(previous, sample)
                anchored = anchor is not None
                run.append(anchor if anchored else previous)
        if (
            moving
            and run
            and odo is not None
            and run_odo is not None
            and odo == run_odo
            and not advanced
            and run_odo_ts is not None
            and ts - run_odo_ts > MOVING_WITHOUT_ODOMETER_SECONDS
        ):
            # Issue #54: speed and gear claim movement, but the odometer - whole
            # kilometres, and it would advance within 20 minutes even at the
            # 3 km/h floor - has not moved for 45 minutes. That is a stale drive
            # block (an old frame a merge kept), not a drive: cut the run at the
            # last odometer change and do not let it start the next one. This is
            # what split the 20 Dec drives that came out as one 11 h 45 m trip.
            while run and int(run[-1]["ts"]) > run_odo_ts:
                run.pop()
            flush()
            suspicious = True
            if odo_changed:
                odo_seen, odo_anchor = odo, sample
            previous = sample
            continue
        if moving:
            # The gap check does not apply to an anchor just read past: it is
            # earlier than the advance by definition (its own span is credited
            # as moving time below).
            if (
                run
                and not anchored
                and ts - int(run[-1]["ts"]) > TRIP_GAP_SECONDS
                and not _odometer_bridges_gap(run[-1], sample)
            ):
                flush()
            if not run:
                run.append(sample)
                run_odo = odo
                run_odo_ts = ts if odo is not None else None
            else:
                run.append(sample)
                if odo is not None and (run_odo is None or odo != run_odo):
                    run_odo = odo
                    run_odo_ts = ts
        elif run:
            # A parked sample is never part of the trip: appending it let the
            # run absorb whatever came next (a charge reports a sample a
            # minute, so the gap never expired and an entire charging session
            # became the trip's tail). The run stays open across a traffic
            # light until the next moving sample's gap check, a charging
            # sample, or the gap itself ends it.
            if (
                sample.get("charging")
                or int(sample["ts"]) - int(run[-1]["ts"]) > TRIP_GAP_SECONDS
            ):
                flush()
        if odo_changed:
            odo_seen, odo_anchor = odo, sample
        previous = sample
    flush()
    return trips, tracks


# ── charges ─────────────────────────────────────────────────


def _charging_evidence(sample: Mapping[str, Any]) -> bool:
    """Whether this observation itself says the car was charging (issue #74)."""
    if sample.get("charging"):
        return True
    power = _number(sample.get("power_kw"))
    return power is not None and power > CHARGING_POWER_FLOOR_KW


def _power_measurement(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[float | None, float]:
    """Charger energy and covered seconds over *consecutive observed* intervals.

    Issue #74: a non-charging (or unknown) observation inside a logical session
    is a boundary, not a gap to bridge with the next charging sample's power.
    Only an interval whose two ends both show charging evidence and a power
    reading counts as measured. Returns ``(kwh or None, seconds covered)``.
    """
    total = 0.0
    covered = 0.0
    seen = False
    for previous, current in zip(rows, rows[1:]):
        power = _number(current.get("power_kw"))
        if power is None:
            continue
        if not (_charging_evidence(previous) and _charging_evidence(current)):
            continue
        dt = int(current["ts"]) - int(previous["ts"])
        if dt <= 0 or dt > CHARGE_GAP_SECONDS:
            # A hole longer than the session's own gap is not an observation.
            continue
        seen = True
        total += power * dt / 3600.0
        covered += dt
    return (round(total, 3) if seen else None), covered


def _integrate_power(rows: Sequence[Mapping[str, Any]]) -> float | None:
    """Charger energy from power x time, in kWh, or None without power.

    Kept as the public arithmetic helper; the session builder calls
    :func:`_power_measurement` over every observation in the session window so
    an idle/unknown sample is a coverage boundary (issue #74).
    """
    return _power_measurement(rows)[0]


def _charge_rise(sample: Mapping[str, Any], previous: Mapping[str, Any] | None) -> bool:
    """Charging evidence from a SoC or range rise while the car is stationary.

    A car polled over REST during a charge reports the rising state of charge
    but no charge flag and no charger power (the charge section in the widget
    stub is incomplete). Without this, the bulk of such a charge was invisible
    and only the last minute - when an MQTT frame arrived - became the session.
    """
    if previous is None or is_moving(sample):
        return False
    dt = int(sample["ts"]) - int(previous["ts"])
    if dt <= 0 or dt > 3600:
        return False
    soc_before, soc_after = _number(previous.get("soc")), _number(sample.get("soc"))
    if (
        soc_before is not None
        and soc_after is not None
        and soc_after - soc_before >= 1
    ):
        return True
    range_before, range_after = (
        _number(previous.get("range_km")), _number(sample.get("range_km"))
    )
    return (
        range_before is not None
        and range_after is not None
        and range_after - range_before >= 4
    )


def _car_charge_energy(
    samples: Sequence[Mapping[str, Any]],
    *,
    started: int,
    ended: int,
    range_gain: float | None,
) -> float | None:
    """The car's own energy field, only as a last resort.

    ``usageElectricity`` is exactly ``addedRange`` x 0.15 kWh/km (issue #65):
    the car's range estimate converted at a fixed rate, not a measurement. It
    therefore never replaces the state-of-charge estimate or the power
    integral - those two are the energy figures; this is consulted only when
    neither exists, and the row stays marked estimated.

    ``chargeStatistics`` describes the charge that just completed and stays in
    the state until the next one. It is matched to the session by its
    ``addedRange``: a block belonging to a different charge cannot be attached
    to this one. The block's own ``chargeTime`` is a second witness (issue #54:
    a 38 kWh figure appeared on a 54 kWh DC charge) - the car's duration has
    to be compatible with the session's, or the block is from another charge
    whose added range merely happens to be close. Both tolerances are tight
    (issue #65): 5 km / 8 % and 60 s / 10 %, not 8 km / 15 % and 300 s / 25 %.
    """
    if range_gain is None or range_gain <= 0:
        return None
    duration = ended - started
    for row in samples:
        ts = int(row["ts"])
        if ts < ended - 60 or ts > ended + 12 * 3600:
            continue
        added = _number(row.get("charge_added_range_km"))
        usage = _number(row.get("charge_usage_kwh"))
        if added is None or usage is None or usage <= 0:
            continue
        if abs(added - range_gain) > max(
            CAR_CHARGE_RANGE_KM, added * CAR_CHARGE_RANGE_RATIO
        ):
            continue
        charge_time = _number(row.get("charge_time_ms"))
        if charge_time is not None and charge_time > 0:
            own_duration = charge_time / 1000.0
            if abs(own_duration - duration) > max(
                CAR_CHARGE_TIME_SECONDS, CAR_CHARGE_TIME_RATIO * duration
            ):
                continue
        return usage
    return None


def segment_charges(
    samples: Sequence[Mapping[str, Any]],
    *,
    capacity_kwh: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Split ordered samples into charging sessions, with a taper curve each.

    A sample counts as charging if the car says so, or if it is parked and the
    SoC/range rose since the previous sample. The higher-rate bulk of a charge
    can arrive over REST, where only the state of charge is present.
    """
    charges: list[dict[str, Any]] = []
    curves: dict[str, list[dict[str, Any]]] = {}
    run: list[Mapping[str, Any]] = []
    all_samples = list(samples)

    def flush() -> None:
        if not run:
            return
        rows = list(run)
        run.clear()
        if len(rows) < 2:
            return
        started, ended = int(rows[0]["ts"]), int(rows[-1]["ts"])
        duration = ended - started
        soc_values = [_number(r.get("soc")) for r in rows]
        soc_known = [value for value in soc_values if value is not None]
        soc_start = soc_known[0] if soc_known else None
        soc_end = soc_known[-1] if soc_known else None
        soc_kwh = _soc_energy(
            # Charging raises SoC, so the sign is the other way round from a trip.
            soc_end, soc_start, capacity_kwh
        )
        window = [
            sample for sample in all_samples
            if started <= int(sample["ts"]) <= ended
        ]
        power_kwh, power_covered_s = _power_measurement(window)
        power_coverage = (
            round(min(1.0, power_covered_s / duration), 4) if duration > 0 else 0.0
        )
        ranges = [r for r in (_number(r.get("range_km")) for r in rows) if r is not None]
        range_gain = (ranges[-1] - ranges[0]) if len(ranges) >= 2 else None
        # Issue #65: the car's chargeStatistics.usageElectricity is exactly
        # addedRange x 0.15 kWh/km - its range estimate converted at a fixed
        # rate, not a measurement. It must not replace the state-of-charge
        # estimate: the range follows recent consumption (40.5 kWh after a
        # downhill drive, 33.15 kWh after a motorway run, for 46-56 % of an
        # 80 kWh pack). SoC x capacity is the energy into the pack; the power
        # integral stands in only when the SoC cannot be read, and the car's
        # statistics block is a last resort, always flagged estimated.
        if soc_kwh is not None:
            energy = soc_kwh
        elif power_kwh is not None:
            energy = power_kwh
        else:
            car_energy = _car_charge_energy(
                all_samples, started=started, ended=ended, range_gain=range_gain
            )
            if car_energy is None:
                return
            energy = car_energy
        estimated = (
            soc_kwh is None
            or power_kwh is None
            or power_coverage < CHARGE_POWER_MIN_COVERAGE
            or abs(power_kwh - soc_kwh)
            > CHARGE_ENERGY_TOLERANCE * max(energy, 0.1)
        )
        if energy < MIN_CHARGE_KWH:
            return
        flagged = any(bool(r.get("charging")) for r in rows)
        powered = any(
            (_number(r.get("power_kw")) or 0.0) > CHARGING_POWER_FLOOR_KW
            for r in rows
        )
        if not flagged and not powered and duration < MIN_RISE_CHARGE_SECONDS:
            # A 1 % SoC step a few seconds wide (seen while driving, or a
            # rounding wobble) is not a charging session (issue #54).
            return
        powers = [p for p in (_number(r.get("power_kw")) for r in rows) if p is not None]
        peak = max(powers) if powers else None
        odo = next((_number(r.get("odometer_km")) for r in rows if _number(r.get("odometer_km")) is not None), None)
        fix = next(((r.get("lat"), r.get("lon")) for r in rows if r.get("lat") is not None), (None, None))
        charge_id = f"charge:{rows[0].get('vin')}:{started}"
        charges.append({
            "id": charge_id,
            "vin": rows[0].get("vin"),
            "started_at": started,
            "ended_at": ended,
            "energy_kwh": round(energy, 3),
            "soc_start": soc_start,
            "soc_end": soc_end,
            "range_start_km": ranges[0] if ranges else None,
            "range_end_km": ranges[-1] if ranges else None,
            "peak_power_kw": peak,
            "avg_power_kw": (
                round(energy / (duration / 3600), 2) if duration > 0 else None
            ),
            "duration_s": duration,
            # A charge seen only over REST has no power to read. Its own
            # average still separates a fast charge from AC: the fleet's AC
            # tops out at 11 kW, so an average at or above DC_PEAK_KW cannot be
            # AC (issue #54 follow-up: a ~54 kWh DC charge in 16 minutes was
            # shown as AC).
            "is_dc": 1 if (
                peak >= DC_PEAK_KW
                if peak is not None
                else duration > 0 and energy / (duration / 3600) >= DC_PEAK_KW
            ) else 0,
            "odometer_km": odo,
            "cost": None,
            "currency": None,
            "start_lat": fix[0],
            "start_lon": fix[1],
            "estimated": 1 if estimated else 0,
            "power_kwh": power_kwh,
            "power_coverage": power_coverage,
            # Same column the export's measured charges fill with the fraction
            # of the session its samples described; for a live charge this is
            # the fraction whose charging power was actually observed (#74).
            "coverage": power_coverage,
        })
        # Power for a REST sample is not reported; the energy per SoC point
        # implied by the session's own energy gives the taper a shape instead of
        # a zero that reads as "the charger stopped".
        soc_gain = (soc_end - soc_start) if soc_start is not None and soc_end is not None else None
        if soc_gain and soc_gain > 0:
            kwh_per_point = energy / soc_gain
        elif capacity_kwh:
            kwh_per_point = capacity_kwh / 100.0
        else:
            kwh_per_point = None
        curve: list[dict[str, Any]] = []
        measured_peak = (
            peak if peak is not None and peak > CHARGING_POWER_FLOOR_KW else None
        )
        anchor: Mapping[str, Any] | None = None
        anchor_index = 0
        for index, row in enumerate(rows):
            ts = int(row["ts"])
            # Move the trailing-window anchor to the most recent observation at
            # least one window before this row. This is the same as searching
            # rows[:index] backwards, but linear over the session.
            while (
                anchor_index < index
                and ts - int(rows[anchor_index]["ts"])
                >= CHARGE_CURVE_WINDOW_SECONDS
            ):
                anchor = rows[anchor_index]
                anchor_index += 1
            power = _number(row.get("power_kw"))
            implied: float | None = None
            measured = power is not None and (
                power > CHARGING_POWER_FLOOR_KW or bool(row.get("charging"))
            )
            if measured:
                implied = power
            elif kwh_per_point is not None and anchor is not None:
                after = _number(row.get("soc"))
                if after is not None:
                    before = _number(anchor.get("soc"))
                    dt = ts - int(anchor["ts"])
                    if (
                        before is not None
                        and after > before
                        and dt >= CHARGE_CURVE_WINDOW_SECONDS
                    ):
                        implied = round(
                            (after - before) * kwh_per_point
                            / (dt / 3600.0),
                            1,
                        )
                        if measured_peak is not None:
                            implied = min(implied, measured_peak)
            curve.append({
                "ts": row.get("ts"),
                "power_kw": implied,
                "soc": row.get("soc"),
            })
        curves[charge_id] = curve

    for index, sample in enumerate(all_samples):
        previous = all_samples[index - 1] if index > 0 else None
        flag = bool(sample.get("charging"))
        rising = _charge_rise(sample, previous)
        if flag or rising:
            if run and int(sample["ts"]) - int(run[-1]["ts"]) > CHARGE_GAP_SECONDS:
                flush()
            if (
                not run
                and rising
                and previous is not None
                and not is_moving(previous)
                and int(sample["ts"]) - int(previous["ts"]) <= 3600
            ):
                # The last sample before the rise is the session's baseline; it
                # carries the pre-charge SoC and range.
                run.append(previous)
            run.append(sample)
        elif run:
            # A non-charging sample is never appended. A moving sample ends the
            # charge at once; a parked dip leaves the run open, so charging
            # that resumes inside the gap is still one session.
            if (
                is_moving(sample)
                or int(sample["ts"]) - int(run[-1]["ts"]) > CHARGE_GAP_SECONDS
            ):
                flush()
    flush()
    return charges, curves


# ── daily rollups ───────────────────────────────────────────


def local_day(ts: int, tz: timezone) -> str:
    """``YYYY-MM-DD`` in the household's timezone, not UTC.

    A 07:00 drive in Sydney is the previous UTC day; storing UTC days would put
    Monday's commute on Sunday in every chart.
    """
    return datetime.fromtimestamp(int(ts), tz=tz).date().isoformat()


def daily_rows(
    trips: Iterable[Mapping[str, Any]],
    charges: Iterable[Mapping[str, Any]],
    *,
    vin: str,
    tz: timezone,
) -> list[dict[str, Any]]:
    """One row per local day that has a trip or a charge."""
    days: dict[str, dict[str, Any]] = {}
    for trip in trips:
        day = local_day(int(trip["started_at"]), tz)
        row = days.setdefault(day, {
            "vin": vin, "day": day, "distance_km": 0.0, "energy_kwh": 0.0,
            "charge_kwh": 0.0, "trips": 0, "charges": 0,
        })
        row["distance_km"] += float(trip.get("distance_km") or 0)
        row["energy_kwh"] += float(trip.get("energy_kwh") or 0)
        row["trips"] += 1
    for charge in charges:
        day = local_day(int(charge["started_at"]), tz)
        row = days.setdefault(day, {
            "vin": vin, "day": day, "distance_km": 0.0, "energy_kwh": 0.0,
            "charge_kwh": 0.0, "trips": 0, "charges": 0,
        })
        row["charge_kwh"] += float(charge.get("energy_kwh") or 0)
        row["charges"] += 1
    for row in days.values():
        row["distance_km"] = round(row["distance_km"], 2)
        row["energy_kwh"] = round(row["energy_kwh"], 2)
        row["charge_kwh"] = round(row["charge_kwh"], 2)
    return [days[day] for day in sorted(days)]


def month_bounds(day: str) -> tuple[str, str]:
    """First and last day of the month that *day* falls in."""
    first = day[:8] + "01"
    year, month = int(day[:4]), int(day[5:7])
    if month == 12:
        nxt = f"{year + 1}-01-01"
    else:
        nxt = f"{year}-{month + 1:02d}-01"
    last = (
        datetime.fromisoformat(nxt).date().toordinal() - 1
    )
    return first, datetime.fromordinal(last).date().isoformat()
