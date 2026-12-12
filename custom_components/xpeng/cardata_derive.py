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

#: Two moving runs closer than this are one trip.
TRIP_GAP_SECONDS = 600

#: A trip shorter than either bound is noise, not a drive.
MIN_TRIP_SECONDS = 90
MIN_TRIP_KM = 0.3

#: Two charging runs closer than this are one session.
CHARGE_GAP_SECONDS = 900

#: Below this a charge is a top-up blip, matching the integration's own floor.
MIN_CHARGE_KWH = 0.3

#: Peak charger power above this means DC fast charging. Fleet AC tops out at
#: 11 kW, so the margin is wide on purpose.
DC_PEAK_KW = 20.0

#: How far the power integral may differ from the SoC estimate before the row is
#: marked estimated. Charger losses and a coarse SoC make a few percent normal.
CHARGE_ENERGY_TOLERANCE = 0.15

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


def cable_attached(charge: Mapping[str, Any]) -> bool:
    """Whether a connector is in the port, by the integration's own rule."""
    state = _number(charge.get("charging_state"))
    if state is not None and int(state) in CHARGING_STATES_PLUGGED:
        return True
    gun = _number(charge.get("charge_gun_status"))
    connector = _number(charge.get("charge_connector_status"))
    if gun is None and connector is None:
        return _number(charge.get("slow_charge_port_status")) == 2
    if gun is not None and gun != 0:
        return True
    return connector in (1, 2, 3, 4, 5, 6)


def normalize_sample(
    state: Any, *, vin: str, ts: int, source: str = "mqtt"
) -> dict[str, Any] | None:
    """One telemetry row from a coordinator state, or None when it has nothing.

    A frame that carries no usable reading is not a sample: storing it would
    invent a parked instant between two real ones and split the trip it sits in.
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

    soc = _valid_soc(charge.get("battery_soc"))
    odometer_km = _number(odometer.get("total_mileage"))
    speed = _valid_speed(interval_drive.get("speed"))
    power = _number(interval_charge.get("power"))
    charging_state = _number(charge.get("charging_state"))

    charging = (
        charging_state is not None and int(charging_state) == CHARGING_STATE_CHARGING
    ) or (power is not None and power > CHARGING_POWER_FLOOR_KW)
    plugged = cable_attached(charge) or charging

    shift_code = _number(drive.get("shift_state"))
    shift = SHIFT_BY_CODE.get(int(shift_code)) if shift_code is not None else None
    if shift is None and _number(ext.get("vehicleMode")) == 2:
        shift = "D"

    latitude, longitude = _position(
        interval_drive.get("latitude"), interval_drive.get("longitude")
    )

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
        "charging": 1 if charging else 0,
        "plugged": 1 if plugged else 0,
        "shift": shift,
        "cabin_c": _number(hvac.get("hvac_inner_temp_float")),
        "outside_c": None,
        "tyre_fl": _number(tpms.get("tpms_pressure_fl")),
        "tyre_fr": _number(tpms.get("tpms_pressure_fr")),
        "tyre_rl": _number(tpms.get("tpms_pressure_rl")),
        "tyre_rr": _number(tpms.get("tpms_pressure_rr")),
        "source": source,
    }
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
    interval = SAMPLE_INTERVAL_SECONDS[activity(current)]
    return int(current["ts"]) - int(last_stored_ts) >= interval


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


def segment_trips(
    samples: Sequence[Mapping[str, Any]],
    *,
    capacity_kwh: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Split ordered samples into trips, with a downsampled track for each."""
    trips: list[dict[str, Any]] = []
    tracks: dict[str, list[dict[str, Any]]] = {}
    run: list[Mapping[str, Any]] = []

    def flush() -> None:
        if not run:
            return
        rows = list(run)
        run.clear()
        if len(rows) < 2:
            return
        started, ended = int(rows[0]["ts"]), int(rows[-1]["ts"])
        duration = ended - started
        odometers = [_number(r.get("odometer_km")) for r in rows]
        known = [value for value in odometers if value is not None]
        distance = round(known[-1] - known[0], 3) if len(known) >= 2 else 0.0
        if distance < 0:
            distance = 0.0
        if distance < MIN_TRIP_KM:
            # No odometer evidence: integrate speed over the sampled seconds.
            distance = 0.0
            for previous, current in zip(rows, rows[1:]):
                speed = _number(current.get("speed_kmh")) or 0.0
                distance += speed * (int(current["ts"]) - int(previous["ts"])) / 3600
            distance = round(distance, 3)
        if duration < MIN_TRIP_SECONDS or distance < MIN_TRIP_KM:
            return

        moving_s = 0
        for previous, current in zip(rows, rows[1:]):
            speed = _number(current.get("speed_kmh"))
            if speed is not None and speed >= MOVING_SPEED_KMH:
                moving_s += int(current["ts"]) - int(previous["ts"])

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

    for sample in samples:
        if is_moving(sample):
            if run and int(sample["ts"]) - int(run[-1]["ts"]) > TRIP_GAP_SECONDS:
                flush()
            run.append(sample)
        elif run:
            # A parked sample may still sit inside the gap (a traffic light
            # reports 0 km/h), so keep it as the trip's tail and let the gap
            # rule decide when the drive really ended.
            if int(sample["ts"]) - int(run[-1]["ts"]) <= TRIP_GAP_SECONDS:
                run.append(sample)
            else:
                flush()
    flush()
    return trips, tracks


# ── charges ─────────────────────────────────────────────────


def _integrate_power(rows: Sequence[Mapping[str, Any]]) -> float | None:
    """Charger energy from power x time, in kWh, or None without power."""
    total = 0.0
    seen = False
    for previous, current in zip(rows, rows[1:]):
        power = _number(current.get("power_kw"))
        if power is None:
            continue
        seen = True
        dt = int(current["ts"]) - int(previous["ts"])
        if dt <= 0 or dt > 3 * 3600:
            # A gap this large is a hole in the data, not a trickle charge.
            continue
        total += power * dt / 3600.0
    return round(total, 3) if seen else None


def segment_charges(
    samples: Sequence[Mapping[str, Any]],
    *,
    capacity_kwh: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Split ordered samples into charging sessions, with a taper curve each."""
    charges: list[dict[str, Any]] = []
    curves: dict[str, list[dict[str, Any]]] = {}
    run: list[Mapping[str, Any]] = []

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
        power_kwh = _integrate_power(rows)
        candidates = [value for value in (soc_kwh, power_kwh) if value is not None]
        if not candidates:
            return
        energy = max(candidates)
        if energy < MIN_CHARGE_KWH:
            return
        estimated = (
            power_kwh is None
            or soc_kwh is None
            or abs(power_kwh - soc_kwh) > CHARGE_ENERGY_TOLERANCE * max(energy, 0.1)
        )
        powers = [p for p in (_number(r.get("power_kw")) for r in rows) if p is not None]
        peak = max(powers) if powers else None
        ranges = [r for r in (_number(r.get("range_km")) for r in rows) if r is not None]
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
            "is_dc": 1 if peak is not None and peak >= DC_PEAK_KW else 0,
            "odometer_km": odo,
            "cost": None,
            "currency": None,
            "start_lat": fix[0],
            "start_lon": fix[1],
            "estimated": 1 if estimated else 0,
        })
        curves[charge_id] = [
            {
                "ts": row.get("ts"),
                "power_kw": row.get("power_kw"),
                "soc": row.get("soc"),
            }
            for row in _downsample(rows, "curve")
        ]

    for sample in samples:
        if sample.get("charging"):
            if run and int(sample["ts"]) - int(run[-1]["ts"]) > CHARGE_GAP_SECONDS:
                flush()
            run.append(sample)
        elif run:
            if int(sample["ts"]) - int(run[-1]["ts"]) <= CHARGE_GAP_SECONDS:
                run.append(sample)
            else:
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
