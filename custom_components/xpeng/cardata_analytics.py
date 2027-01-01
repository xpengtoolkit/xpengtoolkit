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


def charge_cost(charge: Mapping[str, Any], rate: float | None) -> float | None:
    """What one charge cost: the saved total if there is one, else energy x rate.

    Issue #58: a total the owner entered (a public or free charger) is the
    charge's cost, 0 included - so the test is ``is not None``, not truthiness.
    Without one the flat household rate prices the energy as before.
    """
    saved = _f(charge.get("cost"))
    if saved is not None:
        return round(saved, 2)
    if not rate or rate <= 0:
        return None
    energy = _f(charge.get("energy_kwh")) or 0.0
    if energy <= 0:
        return None
    return round(energy * rate, 2)


def cost_summary(
    charges: Iterable[Mapping[str, Any]],
    rate: float | None,
    currency: str | None = None,
) -> dict[str, Any]:
    """Cost totals split by confirmed currency, with their coverage stated.

    Issue #83: saved totals can be in different currencies (the owner edited
    them, or the configured currency changed), and a charge can have no price.
    Summing them under one label is wrong. Each saved total keeps its own
    currency; rate-based estimates are in the configured currency. When more
    than one currency is present the combined total is unavailable (None) and
    ``by_currency`` carries the honest per-currency sums; ``unpriced`` and
    ``estimated`` say how complete the figure is.
    """
    rows = list(charges)
    saved_currencies = {
        str(charge.get("currency") or "").strip()
        for charge in rows
        if _f(charge.get("cost")) is not None
    }
    if currency is not None:
        display = str(currency).strip()
    elif len(saved_currencies) == 1:
        # Legacy two-argument callers: a sole saved currency is also the
        # sensible rate currency. Mixed stored currencies remain mixed.
        display = next(iter(saved_currencies))
    else:
        display = ""
    totals: dict[str, float] = {}
    saved_count = 0
    estimated_count = 0
    unpriced = 0
    estimated_kwh = 0.0
    for charge in rows:
        saved = _f(charge.get("cost"))
        if saved is not None:
            code = str(charge.get("currency") or display).strip()
            totals[code] = totals.get(code, 0.0) + round(saved, 2)
            saved_count += 1
            continue
        energy = _f(charge.get("energy_kwh")) or 0.0
        if rate and rate > 0 and energy > 0:
            totals[display] = totals.get(display, 0.0) + round(energy * rate, 2)
            estimated_count += 1
            estimated_kwh += energy
        else:
            unpriced += 1
    by_currency = {
        code: round(value, 2) for code, value in sorted(totals.items())
    }
    only = next(iter(by_currency)) if len(by_currency) == 1 else None
    total = by_currency[only] if only is not None else None
    return {
        "total": total,
        "currency": only,
        "by_currency": by_currency,
        "mixed": len(by_currency) > 1,
        "unpriced": unpriced,
        "saved": saved_count,
        "estimated": estimated_count,
        "estimated_kwh": round(estimated_kwh, 2),
        "complete": unpriced == 0 and len(by_currency) <= 1,
    }


def cost_of(
    charges: Iterable[Mapping[str, Any]],
    rate: float | None,
    currency: str | None = None,
) -> float | None:
    """Total cost of the charges in one currency, or None if mixed/unpriced.

    A charge with a saved total contributes that (0 for a free charge); one
    without uses the flat household rate in ``currency``. None when nothing can
    be priced or when the rows span more than one currency (issue #83).
    """
    return cost_summary(charges, rate, currency)["total"]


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
    cost = cost_summary(charges, rate, currency)
    period_cost = cost["total"]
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
            "currency": cost["currency"] if period_cost is not None else None,
            "cost_by_currency": cost["by_currency"],
            "cost_mixed": cost["mixed"],
            "cost_complete": cost["complete"],
            "cost_unpriced": cost["unpriced"],
            "cost_saved": cost["saved"],
            "cost_estimated": cost["estimated"],
            "cost_estimated_kwh": cost["estimated_kwh"],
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
    manual = _f(charge.get("cost"))
    price = charge_cost(charge, rate)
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
        # A saved total is in the currency it was entered in; the rate is the
        # configured currency.
        "currency": (
            (charge.get("currency") or currency) if price is not None else None
        ),
        "manual_cost": manual is not None,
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
    tz: timezone | None = None,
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
    # Cost per month is the sum of each charge's own cost (issue #58), so a
    # saved total lands in the month its charge is in (local time, like the
    # daily buckets). A month with no charge rows at all - old rows pruned, say
    # - still prices its energy at the flat rate, as it did before.
    by_month: dict[str, list[Mapping[str, Any]]] = {}
    zone = tz or timezone.utc
    for charge in charges:
        started = _f(charge.get("started_at"))
        if started is None:
            continue
        key = datetime.fromtimestamp(int(started), tz=zone).strftime("%Y-%m")
        by_month.setdefault(key, []).append(charge)
    for row in months.values():
        row["distance_km"] = round(row["distance_km"], 1)
        row["energy_kwh"] = round(row["energy_kwh"], 1)
        row["charge_kwh"] = round(row["charge_kwh"], 1)
        priced = by_month.get(str(row["month"])) or []
        summary = cost_summary(priced, rate, currency)
        row["cost"] = summary["total"]
        row["currency"] = summary["currency"]
        row["cost_by_currency"] = summary["by_currency"]
        row["cost_mixed"] = summary["mixed"]
        row["cost_unpriced"] = summary["unpriced"]
        row["cost_estimated"] = summary["estimated"]
        row["cost_estimated_kwh"] = summary["estimated_kwh"]
        if summary["total"] is None and not priced and rate and rate > 0:
            # No charge rows survive (old rows pruned): price the day rollup
            # at the configured rate, and say it is a rate estimate.
            row["cost"] = round(row["charge_kwh"] * rate, 2)
            row["currency"] = currency
            row["cost_mixed"] = False
            row["cost_by_currency"] = {currency: row["cost"]}
            row["cost_estimated_kwh"] = round(row["charge_kwh"], 2)
    monthly_trips = [t for t in trips if _f(t.get("energy_kwh")) is not None]
    return {
        "months": sorted(months.values(), key=lambda row: row["month"], reverse=True),
        "consumption_kwh_100km": consumption(monthly_trips),
        "currency": currency,
        "rate": rate,
    }


# ── parked drain ────────────────────────────────────────────

#: Conditions compared between park sessions, and the label the panel shows.
#: A missing signal (older store, or a frame that did not report it) leaves a
#: session out of that comparison rather than counting it as "off".
PARKED_CONDITIONS: tuple[tuple[str, str], ...] = (
    ("xguard", "X-Guard"),
    ("trunk_power", "12 V socket (trunk power)"),
    ("hvac", "A/C or heating"),
    ("keep_warm", "Battery preheating"),
)

#: A wake rate needs most of a day of watched park time. Two hours of it and one
#: wake reads as 12 a day, which is true and useless.
WAKE_RATE_MIN_HOURS = 12.0

#: A comparison needs both sides to be more than one session and a good part of
#: a day, or the "rate" is one parked evening and a rounding error.
PARKED_MIN_CONDITION_HOURS = 12.0
PARKED_MIN_CONDITION_EPISODES = 2

#: A hot cabin is the one environmental condition the car itself reports. 40 °C
#: is where overheat protection tends to start working, not a comfort threshold.
PARKED_HOT_CABIN_C = 40.0

#: A session joins a condition comparison only when that signal was reported for
#: at least this share of it. A 15-minute reading at the end of a 19-hour park
#: says what is on *now*, not what ran all night.
PARKED_MIN_OBSERVED_SHARE = 0.5

#: ...and only when it was clearly on or clearly off for that time. A park that
#: was half X-Guard is not evidence for either side.
PARKED_ON_SHARE = 0.8
PARKED_OFF_SHARE = 0.2


def _share(episode: Mapping[str, Any], key: str) -> float | None:
    """The fraction of a park session a cause signal was on, or None."""
    value = ((episode.get("flags") or {}).get(key) or {}).get("on_share")
    return None if value is None else float(value)


def _covered(episode: Mapping[str, Any], key: str) -> bool:
    """Whether a signal was reported for enough of the session to speak for it."""
    seconds = float(episode.get("seconds") or 0)
    observed = float((((episode.get("flags") or {}).get(key) or {}).get("observed_s")) or 0)
    return seconds > 0 and observed / seconds >= PARKED_MIN_OBSERVED_SHARE


def _classify(episode: Mapping[str, Any], key: str) -> bool | None:
    """True/False when a session was clearly on/off, None when it cannot say."""
    if not _covered(episode, key):
        return None
    share = _share(episode, key)
    if share is None:
        return None
    if share >= PARKED_ON_SHARE:
        return True
    if share <= PARKED_OFF_SHARE:
        return False
    return None


def _parked_group(episodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Totals and a per-day rate for a group of park sessions."""
    hours = sum(_f(episode.get("seconds")) or 0.0 for episode in episodes) / 3600.0
    pct = sum(_f(episode.get("drain_pct")) or 0.0 for episode in episodes)
    known_kwh = [
        _f(episode.get("drain_kwh")) for episode in episodes
        if _f(episode.get("drain_kwh")) is not None
    ]
    kwh = sum(known_kwh) if known_kwh else None
    return {
        "episodes": len(episodes),
        "hours": round(hours, 1),
        "drain_pct": round(pct, 2),
        "drain_kwh": None if kwh is None else round(kwh, 2),
        "rate_pct_per_day": round(pct / hours * 24, 2) if hours > 0 else None,
        "rate_kwh_per_day": (
            round(kwh / hours * 24, 2) if kwh is not None and hours > 0 else None
        ),
    }


def _parked_verdict(
    on: Mapping[str, Any], off: Mapping[str, Any]
) -> str:
    """``higher``, ``lower``, ``similar`` or ``insufficient``."""
    if (
        on["episodes"] < PARKED_MIN_CONDITION_EPISODES
        or off["episodes"] < PARKED_MIN_CONDITION_EPISODES
        or on["hours"] < PARKED_MIN_CONDITION_HOURS
        or off["hours"] < PARKED_MIN_CONDITION_HOURS
        or on["rate_pct_per_day"] is None
        or off["rate_pct_per_day"] is None
    ):
        return "insufficient"
    delta = on["rate_pct_per_day"] - off["rate_pct_per_day"]
    tolerance = max(0.1, abs(off["rate_pct_per_day"]) * 0.15)
    if delta > tolerance:
        return "higher"
    if delta < -tolerance:
        return "lower"
    return "similar"


def _day_epoch(ts: int, tz: timezone) -> int:
    moment = datetime.fromtimestamp(ts, tz)
    return int(datetime(moment.year, moment.month, moment.day, tzinfo=tz).timestamp())


def parked_drain(
    *,
    vin: str,
    name: str | None,
    usable_kwh: float | None,
    episodes: Sequence[Mapping[str, Any]],
    last_sample: Mapping[str, Any] | None,
    rate: float | None,
    currency: str,
    first_day: str,
    last_day: str,
    signals_since: int | None,
    wakes_since: int | None = None,
    now: datetime,
    tz: timezone,
) -> dict[str, Any]:
    """The Parked tab: how much the car drained standing still, and what ran.

    The unit of measurement is the whole park session, not the interval between
    two samples: XPENG reports charge in whole percent, so a 15-minute interval
    that happens to cross a 1 % boundary reads as 4 %/h and one that does not
    reads as zero. Averaged over a night, the same data gives the standby drain.

    The comparison below is an association, never a proof. X-Guard, a 12 V socket
    and the climate often run together and the owner switches them for reasons
    of their own, so the payload says "higher with X-Guard on" and not "X-Guard
    caused this".
    """
    usable = _f(usable_kwh)
    all_episodes = [dict(episode) for episode in episodes]
    plausible = [episode for episode in all_episodes if episode.get("plausible")]
    long = [episode for episode in plausible if episode.get("grade") == "long"]

    # Ongoing session: the newest sample is parked and belongs to the last run.
    live_sample = last_sample if isinstance(last_sample, Mapping) else None
    for episode in all_episodes:
        episode["ongoing"] = False
    if live_sample is not None and all_episodes:
        newest_ts = int(live_sample.get("ts") or 0)
        newest_parked = (
            not live_sample.get("charging")
            and not live_sample.get("plugged")
            and live_sample.get("shift") not in ("D", "R", "N")
        )
        candidate = all_episodes[-1]
        if newest_parked and int(candidate.get("ended_at") or 0) == newest_ts:
            candidate["ongoing"] = True

    # ── totals and the gap-free daily series ──
    daily: dict[str, dict[str, Any]] = {}
    cursor_day = date.fromisoformat(first_day)
    last_date = date.fromisoformat(last_day)
    while cursor_day <= last_date:
        daily[cursor_day.isoformat()] = {
            "day": cursor_day.isoformat(), "drain_pct": 0.0, "drain_kwh": 0.0,
            "hours": 0.0, "episodes": 0, "wakes": 0, "has_kwh": False,
        }
        cursor_day += timedelta(days=1)
    period_start = _day_epoch(
        int(datetime.fromisoformat(first_day).replace(tzinfo=tz).timestamp()), tz
    )
    period_end = int(
        (datetime.fromisoformat(last_day).replace(tzinfo=tz) + timedelta(days=1)).timestamp()
    )

    for episode in plausible:
        started = int(episode.get("started_at") or 0)
        ended = int(episode.get("ended_at") or 0)
        total = max(1, ended - started)
        started_iso = datetime.fromtimestamp(started, tz).date().isoformat()
        if started_iso in daily:
            daily[started_iso]["episodes"] += 1
        cursor = max(started, period_start)
        stop = min(ended, period_end)
        while cursor < stop:
            day_start = _day_epoch(cursor, tz)
            day_end = int(
                (datetime.fromtimestamp(day_start, tz) + timedelta(days=1)).timestamp()
            )
            segment_end = min(stop, day_end)
            share = (segment_end - cursor) / total
            key = datetime.fromtimestamp(cursor, tz).date().isoformat()
            bucket = daily.get(key)
            if bucket is not None:
                bucket["drain_pct"] += (_f(episode.get("drain_pct")) or 0.0) * share
                bucket["hours"] += (segment_end - cursor) / 3600.0
                if episode.get("drain_kwh") is not None:
                    bucket["drain_kwh"] += (_f(episode.get("drain_kwh")) or 0.0) * share
                    bucket["has_kwh"] = True
            cursor = segment_end
        # Wake-ups belong to the day they happened on, not to the drain split.
        for wake_ts in episode.get("wake_times") or []:
            wake_day = datetime.fromtimestamp(int(wake_ts), tz).date().isoformat()
            if wake_day in daily:
                daily[wake_day]["wakes"] += 1

    series = []
    for bucket in daily.values():
        series.append({
            "day": bucket["day"],
            "drain_pct": round(bucket["drain_pct"], 2),
            "drain_kwh": round(bucket["drain_kwh"], 2) if bucket["has_kwh"] else None,
            "hours": round(bucket["hours"], 1),
            "episodes": bucket["episodes"],
            "wakes": bucket["wakes"],
            "cost": (
                round(bucket["drain_kwh"] * rate, 2)
                if bucket["has_kwh"] and rate and rate > 0 else None
            ),
        })

    totals = _parked_group(plausible)
    totals["excluded"] = len(all_episodes) - len(plausible)
    totals["cost"] = (
        round(totals["drain_kwh"] * rate, 2)
        if totals["drain_kwh"] is not None and rate and rate > 0 else None
    )
    # Wakes are counted over the sessions the totals already use, so the rate
    # and the wake count describe the same set of parks.
    total_wakes = sum(int(_f(episode.get("wakes")) or 0) for episode in plausible)
    integration_wakes = sum(
        int(_f(episode.get("wakes_integration")) or 0) for episode in plausible
    )
    totals["wakes"] = total_wakes
    totals["wakes_integration"] = integration_wakes
    totals["wakes_car"] = total_wakes - integration_wakes
    # The rate uses only the park time wake recording actually covered: a store
    # that began recording yesterday and holds a month of parks would otherwise
    # report a rate diluted by sessions nobody watched.
    tracked_seconds = 0.0
    tracked_kwh = 0.0
    tracked_has_kwh = False
    if wakes_since is not None:
        for episode in plausible:
            seconds = int(episode.get("seconds") or 0)
            start = max(int(episode.get("started_at") or 0), int(wakes_since))
            end = int(episode.get("ended_at") or 0)
            if end <= start or seconds <= 0:
                continue
            overlap = end - start
            tracked_seconds += overlap
            if episode.get("drain_kwh") is not None:
                # Drain is only known across a whole park, so the watched part's
                # share is the park's drain prorated by time. It is an
                # association, not what one wake costs.
                tracked_kwh += float(episode["drain_kwh"]) * overlap / seconds
                tracked_has_kwh = True
    totals["wakes_hours"] = round(tracked_seconds / 3600, 1)
    totals["wakes_per_day"] = (
        round(total_wakes / (tracked_seconds / 3600) * 24, 2)
        if tracked_seconds >= WAKE_RATE_MIN_HOURS * 3600 else None
    )
    # The numerator covers only the park time wake recording watched, and it is
    # withheld until that window is long enough to mean anything - the same rule
    # the rate follows. A park that started a day before wake tracking did would
    # otherwise charge its whole drain to the one wake at the end.
    totals["drain_kwh_tracked"] = (
        round(tracked_kwh, 2) if tracked_has_kwh else None
    )
    totals["drain_kwh_per_wake"] = (
        round(tracked_kwh / total_wakes, 3)
        if tracked_has_kwh and total_wakes
        and tracked_seconds >= WAKE_RATE_MIN_HOURS * 3600 else None
    )

    # ── conditions ──
    conditions: list[dict[str, Any]] = []
    for key, label in PARKED_CONDITIONS:
        on: list[Mapping[str, Any]] = []
        off: list[Mapping[str, Any]] = []
        for episode in long:
            state = _classify(episode, key)
            if state is True:
                on.append(episode)
            elif state is False:
                off.append(episode)
        if not on and not off:
            continue
        on_stats = _parked_group(on)
        off_stats = _parked_group(off)
        verdict = _parked_verdict(on_stats, off_stats)
        delta = None
        if (
            on_stats["rate_pct_per_day"] is not None
            and off_stats["rate_pct_per_day"] is not None
        ):
            delta = round(
                on_stats["rate_pct_per_day"] - off_stats["rate_pct_per_day"], 2
            )
        conditions.append({
            "key": key,
            "label": label,
            "on": on_stats,
            "off": off_stats,
            "delta_pct_per_day": delta,
            "verdict": verdict,
        })

    hot = [
        episode for episode in long
        if _f(episode.get("cabin_max_c")) is not None
    ]
    if hot:
        on = [
            episode for episode in hot
            if (_f(episode.get("cabin_max_c")) or 0) >= PARKED_HOT_CABIN_C
        ]
        off = [episode for episode in hot if episode not in on]
        on_stats, off_stats = _parked_group(on), _parked_group(off)
        conditions.append({
            "key": "cabin_hot",
            "label": f"Cabin {PARKED_HOT_CABIN_C:.0f} °C or hotter",
            "on": on_stats,
            "off": off_stats,
            "delta_pct_per_day": (
                round(on_stats["rate_pct_per_day"] - off_stats["rate_pct_per_day"], 2)
                if on_stats["rate_pct_per_day"] is not None
                and off_stats["rate_pct_per_day"] is not None else None
            ),
            "verdict": _parked_verdict(on_stats, off_stats),
        })

    # ── X-Guard × 12 V socket, the pair the owner asked about ──
    combos: list[dict[str, Any]] = []
    for xguard in (True, False):
        for trunk in (True, False):
            group = []
            for episode in long:
                if _classify(episode, "xguard") != xguard:
                    continue
                if _classify(episode, "trunk_power") != trunk:
                    continue
                group.append(episode)
            if not group:
                continue
            label = (
                "X-Guard + 12 V socket" if xguard and trunk
                else "X-Guard only" if xguard
                else "12 V socket only" if trunk
                else "neither recorded"
            )
            combos.append({
                "label": label,
                "xguard": xguard,
                "trunk_power": trunk,
                **_parked_group(group),
            })

    findings: list[str] = []
    for condition in conditions:
        if condition["verdict"] in ("higher", "lower"):
            more = "more" if condition["verdict"] == "higher" else "less"
            findings.append(
                f"{condition['label']}: {abs(condition['delta_pct_per_day']):.2f} %/day "
                f"{more} drain than when it is off "
                f"({condition['on']['hours']:.1f} h on vs {condition['off']['hours']:.1f} h off)."
            )
    if not findings:
        comparable = [
            condition for condition in conditions
            if condition["verdict"] != "insufficient"
        ]
        if comparable:
            findings.append(
                "No recorded condition separates the park sessions yet; the "
                "drain shown is the car's standby load."
            )
        else:
            findings.append(
                "A comparison needs at least two long parks with the cause "
                "signal reported for most of each; until then the drain shown "
                "is the total, not an attributed one."
            )

    if total_wakes:
        rate = totals["wakes_per_day"]
        wake_note = (
            f"{total_wakes} wake-up{'s' if total_wakes != 1 else ''} in "
            f"{totals['wakes_hours']:.1f} parked hours"
            + (f" ({rate:.1f}/day)" if rate is not None else "")
            + f"; {integration_wakes} asked for by this integration."
        )
    else:
        wake_note = (
            "No wake-up recorded yet: a wake needs a full state after at least "
            "ten minutes without one."
        )

    # ── live / ongoing ──
    live: dict[str, Any] = {"available": False}
    if live_sample is not None:
        ongoing = next((e for e in all_episodes if e.get("ongoing")), None)
        live = {
            "available": True,
            "ts": live_sample.get("ts"),
            "soc": _round(_f(live_sample.get("soc")), 0),
            "range_km": _round(_f(live_sample.get("range_km")), 0),
            "parked": bool(
                not live_sample.get("charging")
                and not live_sample.get("plugged")
                and live_sample.get("shift") not in ("D", "R", "N")
                and (_f(live_sample.get("speed_kmh")) or 0) < 3
            ),
            "xguard": live_sample.get("xguard"),
            "trunk_power": live_sample.get("trunk_power"),
            "hvac": live_sample.get("hvac"),
            "keep_warm": live_sample.get("keep_warm"),
            "hvac_kind": live_sample.get("hvac_kind"),
            "cabin_c": _round(_f(live_sample.get("cabin_c")), 1),
            "parked_since": ongoing.get("started_at") if ongoing else None,
            "parked_seconds": ongoing.get("seconds") if ongoing else None,
            "parked_drain_pct": ongoing.get("drain_pct") if ongoing else None,
            "wakes": ongoing.get("wakes") if ongoing else None,
        }

    return {
        "vehicle": {"vin": vin, "name": name, "usable_kwh": usable},
        "period": {"from": first_day, "to": last_day},
        "generated_at": int(now.timestamp()),
        "currency": currency,
        "rate": rate,
        "totals": totals,
        "daily": series,
        "episodes": all_episodes,
        "conditions": conditions,
        "combinations": combos,
        "findings": findings,
        "live": live,
        "signals": {
            "since": signals_since,
            "recorded": signals_since is not None,
        },
        "wake_tracking": {
            "since": wakes_since,
            "recorded": wakes_since is not None,
        },
        "note": (
            "Rates compare whole park sessions of four hours or more; charge is "
            "reported in whole percent, so shorter sessions cannot resolve the "
            "standby drain. Conditions overlap and are not switched at random, "
            "so a difference is an association, not proof of cause."
        ),
        "wake_note": wake_note,
    }
