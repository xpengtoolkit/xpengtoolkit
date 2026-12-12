"""The figures the panel renders, computed from stored rows only.

Every function here takes plain dictionaries and returns JSON-ready values, so
the same numbers are testable without Home Assistant and the HTTP layer stays a
thin reader. The panel never computes a total itself: two places doing
arithmetic are two places to disagree.

Units are the car's: km, kWh, °C, kPa, and the household currency. Rates are
user-supplied - this module never invents a price for energy it cannot price.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence


def _f(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def day_range(now: datetime, tz: timezone, days: int) -> tuple[str, str]:
    """Inclusive local-day range ending on *now*'s local day."""
    today = now.astimezone(tz).date()
    first = today - timedelta(days=max(days, 1) - 1)
    return first.isoformat(), today.isoformat()


def epoch_bounds(first_day: str, last_day: str, tz: timezone) -> tuple[int, int]:
    """Epoch seconds covering the two local days end to end."""
    start = datetime.fromisoformat(first_day).replace(tzinfo=tz)
    end = datetime.fromisoformat(last_day).replace(tzinfo=tz) + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def consumption(trips: Iterable[Mapping[str, Any]]) -> float | None:
    """kWh/100 km over trips that carry both distance and energy.

    A trip whose energy is unknown is left out of *both* sides of the ratio:
    including its distance against a smaller energy total would report an
    efficiency no drive ever had.
    """
    distance = 0.0
    energy = 0.0
    seen = False
    for trip in trips:
        distance_km = _f(trip.get("distance_km")) or 0.0
        energy_kwh = _f(trip.get("energy_kwh"))
        if energy_kwh is None or distance_km <= 0:
            continue
        distance += distance_km
        energy += energy_kwh
        seen = True
    if not seen or distance < 1:
        return None
    return round(energy / distance * 100, 1)


def cost_of(charges: Iterable[Mapping[str, Any]], rate: float | None) -> float | None:
    """Total charge cost at a flat household rate, or None without one."""
    if not rate or rate <= 0:
        return None
    energy = sum(_f(charge.get("energy_kwh")) or 0.0 for charge in charges)
    if energy <= 0:
        return None
    return round(energy * rate, 2)


def by_day(
    rows: Sequence[Mapping[str, Any]], first_day: str, last_day: str
) -> list[dict[str, Any]]:
    """Fill a gap-free series; a day with no data is a real zero, not a hole."""
    held = {str(row.get("day")): row for row in rows}
    series: list[dict[str, Any]] = []
    cursor = date.fromisoformat(first_day)
    last = date.fromisoformat(last_day)
    while cursor <= last:
        key = cursor.isoformat()
        row = held.get(key) or {}
        series.append({
            "day": key,
            "distance_km": round(_f(row.get("distance_km")) or 0.0, 1),
            "charge_kwh": round(_f(row.get("charge_kwh")) or 0.0, 1),
            "energy_kwh": round(_f(row.get("energy_kwh")) or 0.0, 1),
            "trips": int(row.get("trips") or 0),
            "charges": int(row.get("charges") or 0),
        })
        cursor += timedelta(days=1)
    return series


def highlights(
    trips: Sequence[Mapping[str, Any]], charges: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The handful of "best of" figures a highlights strip shows."""
    longest = max(trips, key=lambda t: _f(t.get("distance_km")) or 0, default=None)
    longest_charge = max(
        charges, key=lambda c: _f(c.get("energy_kwh")) or 0, default=None
    )
    fastest = max(charges, key=lambda c: _f(c.get("peak_power_kw")) or 0, default=None)
    return {
        "longest_trip": None if longest is None else {
            "id": longest.get("id"),
            "started_at": longest.get("started_at"),
            "distance_km": _round(_f(longest.get("distance_km"))),
            "duration_s": longest.get("duration_s"),
        },
        "biggest_charge": None if longest_charge is None else {
            "id": longest_charge.get("id"),
            "started_at": longest_charge.get("started_at"),
            "energy_kwh": _round(_f(longest_charge.get("energy_kwh"))),
            "peak_power_kw": _round(_f(longest_charge.get("peak_power_kw"))),
        },
        "fastest_charge": None if fastest is None else {
            "id": fastest.get("id"),
            "started_at": fastest.get("started_at"),
            "peak_power_kw": _round(_f(fastest.get("peak_power_kw"))),
        },
    }


def overview(
    *,
    vin: str,
    name: str | None,
    daily: Sequence[Mapping[str, Any]],
    trips: Sequence[Mapping[str, Any]],
    charges: Sequence[Mapping[str, Any]],
    totals: Mapping[str, Any],
    rate: float | None,
    currency: str,
    first_day: str,
    last_day: str,
    usable_kwh: float | None,
    last_sample: Mapping[str, Any] | None,
    now: datetime,
    tz: timezone,
) -> dict[str, Any]:
    """Everything the Overview tab needs, in one payload."""
    series = by_day(daily, first_day, last_day)
    distance = sum(day["distance_km"] for day in series)
    charged = sum(day["charge_kwh"] for day in series)
    trips_in_range = [t for t in trips if _f(t.get("distance_km")) is not None]
    consumption_kwh_100km = consumption(trips_in_range)
    period_cost = cost_of(charges, rate)
    best = max(series, key=lambda day: day["distance_km"], default=None)

    recent_trips = sorted(
        trips, key=lambda t: int(t.get("started_at") or 0), reverse=True
    )[:5]
    recent_charges = sorted(
        charges, key=lambda c: int(c.get("started_at") or 0), reverse=True
    )[:5]

    return {
        "vehicle": {"vin": vin, "name": name, "usable_kwh": usable_kwh},
        "period": {"from": first_day, "to": last_day, "days": len(series)},
        "generated_at": int(now.timestamp()),
        "kpis": {
            "distance_km": round(distance, 1),
            "trips": sum(day["trips"] for day in series),
            "charge_kwh": round(charged, 1),
            "consumption_kwh_100km": consumption_kwh_100km,
            "charges": sum(day["charges"] for day in series),
            "cost": period_cost,
            "currency": currency if period_cost is not None else None,
            "best_day": best,
        },
        "lifetime": {
            "distance_km": round(_f(totals.get("distance_km")) or 0.0, 0),
            "trips": int(totals.get("trips") or 0),
            "charge_kwh": round(_f(totals.get("charge_energy_kwh")) or 0.0, 0),
            "charges": int(totals.get("charges") or 0),
            "peak_power_kw": _round(_f(totals.get("peak_power_kw"))),
        },
        "live": live_state(last_sample),
        "series": series,
        "highlights": highlights(trips, charges),
        "recent_trips": [trip_card(trip) for trip in recent_trips],
        "recent_charges": [charge_card(charge, rate, currency) for charge in recent_charges],
    }


def live_state(sample: Mapping[str, Any] | None) -> dict[str, Any]:
    """The last known car state, with how old it is."""
    if not sample:
        return {"available": False}
    ts = sample.get("ts")
    return {
        "available": True,
        "ts": ts,
        "soc": _round(_f(sample.get("soc")), 0),
        "range_km": _round(_f(sample.get("range_km")), 0),
        "odometer_km": _round(_f(sample.get("odometer_km")), 0),
        "speed_kmh": _round(_f(sample.get("speed_kmh")), 0),
        "power_kw": _round(_f(sample.get("power_kw")), 1),
        "charging": bool(sample.get("charging")),
        "plugged": bool(sample.get("plugged")),
        "cabin_c": _round(_f(sample.get("cabin_c")), 1),
        "tyres_kpa": [
            _round(_f(sample.get("tyre_fl"))),
            _round(_f(sample.get("tyre_fr"))),
            _round(_f(sample.get("tyre_rl"))),
            _round(_f(sample.get("tyre_rr"))),
        ],
        "lat": _f(sample.get("lat")),
        "lon": _f(sample.get("lon")),
    }


def trip_card(trip: Mapping[str, Any]) -> dict[str, Any]:
    distance = _f(trip.get("distance_km")) or 0.0
    moving = int(trip.get("moving_s") or 0)
    energy = _f(trip.get("energy_kwh"))
    return {
        "id": trip.get("id"),
        "started_at": trip.get("started_at"),
        "ended_at": trip.get("ended_at"),
        "distance_km": _round(distance),
        "duration_s": int(trip.get("duration_s") or 0),
        "moving_s": moving,
        "energy_kwh": _round(energy, 2),
        "consumption_kwh_100km": (
            round(energy / distance * 100, 1) if energy is not None and distance > 0 else None
        ),
        "max_speed_kmh": _round(_f(trip.get("max_speed_kmh"))),
        "avg_speed_kmh": _round(_f(trip.get("avg_speed_kmh"))),
        "soc_start": _round(_f(trip.get("soc_start")), 0),
        "soc_end": _round(_f(trip.get("soc_end")), 0),
        # Backfilled rows carry the export's measured extras; live rows leave
        # these None rather than inventing them.
        "pack_temp_min": _round(_f(trip.get("pack_temp_min")), 1),
        "pack_temp_max": _round(_f(trip.get("pack_temp_max")), 1),
        "pack_temp_mean": _round(_f(trip.get("pack_temp_mean")), 1),
        "energy_coverage": _round(_f(trip.get("energy_coverage")), 2),
        "max_long_accel": _round(_f(trip.get("max_long_accel")), 2),
        "min_long_accel": _round(_f(trip.get("min_long_accel")), 2),
        "max_lateral_accel": _round(_f(trip.get("max_lateral_accel")), 2),
        "max_steer_angle": _round(_f(trip.get("max_steer_angle")), 0),
        "track_source": trip.get("track_source"),
    }


def charge_card(
    charge: Mapping[str, Any], rate: float | None, currency: str
) -> dict[str, Any]:
    energy = _f(charge.get("energy_kwh")) or 0.0
    price = round(energy * rate, 2) if rate and rate > 0 else None
    return {
        "id": charge.get("id"),
        "started_at": charge.get("started_at"),
        "ended_at": charge.get("ended_at"),
        "energy_kwh": _round(energy, 2),
        "soc_start": _round(_f(charge.get("soc_start")), 0),
        "soc_end": _round(_f(charge.get("soc_end")), 0),
        "range_start_km": _round(_f(charge.get("range_start_km")), 0),
        "range_end_km": _round(_f(charge.get("range_end_km")), 0),
        "peak_power_kw": _round(_f(charge.get("peak_power_kw"))),
        "avg_power_kw": _round(_f(charge.get("avg_power_kw"))),
        "duration_s": int(charge.get("duration_s") or 0),
        "is_dc": bool(charge.get("is_dc")),
        "estimated": bool(charge.get("estimated")),
        "cost": price,
        "currency": currency if price is not None else None,
        "energy_input_kwh": _round(_f(charge.get("energy_input_kwh")), 2),
        "pack_volt_start": _round(_f(charge.get("pack_volt_start")), 0),
        "pack_volt_end": _round(_f(charge.get("pack_volt_end")), 0),
        "pack_volt_min": _round(_f(charge.get("pack_volt_min")), 0),
        "pack_volt_max": _round(_f(charge.get("pack_volt_max")), 0),
        "pack_volt_mean": _round(_f(charge.get("pack_volt_mean")), 0),
        "pack_temp_min": _round(_f(charge.get("pack_temp_min")), 1),
        "pack_temp_max": _round(_f(charge.get("pack_temp_max")), 1),
        "coverage": _round(_f(charge.get("coverage")), 2),
        "implied_pack_kwh": _round(_f(charge.get("implied_pack_kwh")), 1),
    }


def battery_health(
    *,
    daily: Sequence[Mapping[str, Any]],
    charges: Sequence[Mapping[str, Any]],
    live: Mapping[str, Any],
    usable_kwh: float | None,
    first_day: str,
    last_day: str,
) -> dict[str, Any]:
    """State of charge, charge habits and the honest limits of both.

    A pack's state of health needs a capacity measurement this integration does
    not have; what it can show is how the car is being charged and what range a
    full battery reports. The payload says so instead of presenting an estimate
    as a health figure.
    """
    series = by_day(daily, first_day, last_day)
    starts = [_f(charge.get("soc_start")) for charge in charges if _f(charge.get("soc_start")) is not None]
    ends = [_f(charge.get("soc_end")) for charge in charges if _f(charge.get("soc_end")) is not None]
    histogram = [0] * 10
    for value in starts:
        bucket = min(9, max(0, int(value // 10)))
        histogram[bucket] += 1
    ac = sum(1 for charge in charges if not charge.get("is_dc"))
    dc = sum(1 for charge in charges if charge.get("is_dc"))
    return {
        "live": live,
        "usable_kwh": usable_kwh,
        "period": {"from": first_day, "to": last_day},
        "charges": {"total": len(charges), "ac": ac, "dc": dc},
        "soc": {
            "charge_start_avg": _round(sum(starts) / len(starts), 0) if starts else None,
            "charge_end_avg": _round(sum(ends) / len(ends), 0) if ends else None,
            "charge_start_min": _round(min(starts), 0) if starts else None,
            "charge_start_max": _round(max(starts), 0) if starts else None,
            "start_histogram": histogram,
        },
        "series": series,
        "note": (
            "Pack health needs a capacity measurement the car does not report to "
            "this integration; range and charge behaviour are shown instead."
        ),
    }


def monthly_report(
    *,
    daily: Sequence[Mapping[str, Any]],
    trips: Sequence[Mapping[str, Any]],
    charges: Sequence[Mapping[str, Any]],
    rate: float | None,
    currency: str,
) -> dict[str, Any]:
    """Totals grouped by calendar month, newest first."""
    months: dict[str, dict[str, Any]] = {}
    for day in daily:
        key = str(day.get("day"))[:7]
        row = months.setdefault(key, {
            "month": key, "distance_km": 0.0, "energy_kwh": 0.0,
            "charge_kwh": 0.0, "trips": 0, "charges": 0, "cost": None,
        })
        row["distance_km"] += _f(day.get("distance_km")) or 0.0
        row["energy_kwh"] += _f(day.get("energy_kwh")) or 0.0
        row["charge_kwh"] += _f(day.get("charge_kwh")) or 0.0
        row["trips"] += int(day.get("trips") or 0)
        row["charges"] += int(day.get("charges") or 0)
    for row in months.values():
        row["distance_km"] = round(row["distance_km"], 1)
        row["energy_kwh"] = round(row["energy_kwh"], 1)
        row["charge_kwh"] = round(row["charge_kwh"], 1)
        if rate and rate > 0:
            row["cost"] = round(row["charge_kwh"] * rate, 2)
            row["currency"] = currency
    monthly_trips = [t for t in trips if _f(t.get("energy_kwh")) is not None]
    return {
        "months": sorted(months.values(), key=lambda row: row["month"], reverse=True),
        "consumption_kwh_100km": consumption(monthly_trips),
        "currency": currency,
        "rate": rate,
    }
