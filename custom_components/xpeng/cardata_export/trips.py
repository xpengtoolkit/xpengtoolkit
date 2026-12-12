"""
Reconstruct drives from an XPENG data export.

Companion to `parse.py`, which does charging. Both work from measurements
rather than documentation — XPENG describes none of these signals — and the
measurements that shape this module are:

  * **Speed carries a 255 sentinel, and it is not rare.** 30.9% of samples read
    255 km/h. Left in, it is both a fictitious top speed and 700,000 seconds of
    imaginary driving.

  * **Gear 4 is Park, not Drive.** The car reads gear 4 in 95% of all samples
    and gear 1 in 109,137 of the 110,021 moving ones, with gear 3 accounting for
    884 (reverse). Assuming a 1-2-3-4 P-R-N-D order would call the whole month a
    drive.

  * **The odometer only ticks in whole kilometres.** Every one of its 1,980
    forward steps across the month was exactly 1.0 km, and it never went
    backwards. So it is sound as a total and useless per trip — a 2 km errand
    could read 1 or 3. Distance is integrated from speed instead, and the
    odometer is kept alongside as a cross-check.

  * **Current is positive out of the pack.** The mirror of the charging case in
    `parse.py`: discharge is positive, regen negative. Integrating the signed
    value gives net energy, with regen already netted off, which is what a
    consumption figure should reflect.
"""

import bisect
import csv
import io
import logging
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Iterator

from .isotime import read_epoch
from .parse import (
    CURRENT_ABS_MAX,
    MAX_INTEGRATION_STEP_SECONDS,
    SOC_INVALID,
    TEMP_INVALID,
    VOLT_INVALID,
    read_signal,
)

logger = logging.getLogger(__name__)

OPERATION_MARKER = "driving_operation"
POWER_ENERGY_MARKER = "driving_power_energy"

# CAN invalid marker on the speed signal — 30.9% of real samples.
SPEED_INVALID = 255.0

# Odometer sentinel guard. Real values were 52,807-54,787 km.
ODOMETER_MAX_PLAUSIBLE = 2_000_000.0

# Plausibility bounds for the dynamics columns. These are not towing limits:
# they keep an all-ones sentinel out of a "max acceleration" headline.
ACCEL_ABS_MAX = 20.0          # m/s^2; a road car peaks well under this
STEER_ABS_MAX = 1080.0        # degrees; two and a half turns of lock

# Above this the car is moving. Low enough to catch a crawl, high enough that
# sensor noise at a standstill does not start a trip.
MOVING_SPEED_KMH = 0.5

# A stop shorter than this is part of the drive — lights, junctions, a queue.
# Longer, and it is two drives with a stop in between.
MAX_STOP_SECONDS = 300

# Below these a "trip" is a shunt in a car park, not a journey worth listing.
MIN_TRIP_SECONDS = 60
MIN_TRIP_DISTANCE_KM = 0.2


@dataclass
class Trip:
    """One drive, reconstructed from contiguous moving samples."""

    started_at: str
    ended_at: str
    duration_seconds: int
    moving_seconds: int
    distance_km: float
    max_speed_kmh: float
    mean_moving_speed_kmh: float
    sample_count: int
    vin: str | None = None
    odometer_start: float | None = None
    odometer_end: float | None = None
    soc_start: float | None = None
    soc_end: float | None = None
    # Net of regen, positive meaning energy left the pack.
    energy_kwh: float = 0.0
    # The regenerated portion, reported separately because it is interesting.
    regen_kwh: float = 0.0
    included_reverse: bool = False
    # Seconds of the trip for which the power dataset actually had a reading.
    #
    # `duration_seconds` is wall-clock; this is what the integral saw. The two
    # diverge whenever the export drops rows — measured at 90% coverage over a
    # whole month — and the difference is the one thing that says whether
    # `energy_kwh` is a measurement or a floor. A capacity estimate divides by
    # this, so it is not optional.
    energy_seconds: int = 0
    # Cell temperature across the trip, from the same streaming pass. `min` and
    # `max` are extremes, `mean` is the mean of each sample's own midpoint —
    # the figure a temperature gate needs, which min/max cannot supply.
    pack_temp_min: float | None = None
    pack_temp_max: float | None = None
    pack_temp_mean: float | None = None
    #: Longitudinal acceleration, positive accelerating and negative braking.
    max_long_accel: float | None = None
    min_long_accel: float | None = None
    #: Magnitudes, so a left and a right corner read the same.
    max_lateral_accel: float | None = None
    max_steer_angle: float | None = None

    @property
    def energy_coverage(self) -> float:
        """Fraction of the trip the power dataset described. Floor, not guess."""
        if self.duration_seconds <= 0:
            return 0.0
        return max(0.0, min(1.0, self.energy_seconds / self.duration_seconds))

    @property
    def consumption_kwh_per_100km(self) -> float | None:
        if self.distance_km < MIN_TRIP_DISTANCE_KM or self.energy_kwh <= 0:
            return None
        return self.energy_kwh / self.distance_km * 100.0

    @property
    def odometer_distance_km(self) -> float | None:
        """
        Distance per the odometer — a cross-check only.

        Quantised to whole kilometres, so on a short trip it can disagree with
        the integrated distance by most of its own value.
        """
        if self.odometer_start is None or self.odometer_end is None:
            return None
        return self.odometer_end - self.odometer_start

    @property
    def soc_used(self) -> float | None:
        if self.soc_start is None or self.soc_end is None:
            return None
        return self.soc_start - self.soc_end

    def to_dict(self) -> dict:
        data = asdict(self)
        data.update(
            {
                "consumption_kwh_per_100km": self.consumption_kwh_per_100km,
                "odometer_distance_km": self.odometer_distance_km,
                "soc_used": self.soc_used,
                "energy_coverage": round(self.energy_coverage, 4),
            }
        )
        return data


@dataclass(frozen=True)
class MotionSample:
    ts: int
    speed_kmh: float
    odometer_km: float | None
    gear: float | None
    vin: str | None = None
    long_accel: float | None = None
    lat_accel: float | None = None
    steer_angle: float | None = None


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def iter_motion_samples(source: zipfile.ZipFile) -> Iterator[MotionSample]:
    """Stream the operation dataset, dropping speed sentinels."""
    members = [
        info
        for info in source.infolist()
        if OPERATION_MARKER in info.filename and not info.is_dir()
    ]
    if not members:
        logger.warning("[XPENG trips] No %s member in the export", OPERATION_MARKER)

    undated = 0
    for info in members:
        with source.open(info) as handle:
            reader = csv.DictReader(io.TextIOWrapper(handle, "utf-8-sig", errors="replace"))
            for row in reader:
                ts = read_epoch(row.get("timer"))
                if ts is None:
                    undated += 1
                    continue
                speed = read_signal(row.get("esp_vehspd"), SPEED_INVALID)
                if speed is None:
                    continue
                long_accel = read_signal(row.get("esp_vehlongaccel"))
                if long_accel is not None and abs(long_accel) > ACCEL_ABS_MAX:
                    long_accel = None
                lat_accel = read_signal(row.get("esp_vehlateralaccel"))
                if lat_accel is not None and abs(lat_accel) > ACCEL_ABS_MAX:
                    lat_accel = None
                steer = read_signal(row.get("eps_steeringangle"))
                if steer is not None and abs(steer) > STEER_ABS_MAX:
                    steer = None
                yield MotionSample(
                    vin=(row.get("vin") or None),
                    ts=ts,
                    speed_kmh=speed,
                    odometer_km=read_signal(row.get("cdcu_totalodometer"), ODOMETER_MAX_PLAUSIBLE),
                    gear=read_signal(row.get("ldcu_currentgearlev")),
                    long_accel=long_accel,
                    lat_accel=lat_accel,
                    steer_angle=steer,
                )

    if undated:
        logger.warning(
            "[XPENG trips] Dropped %d motion row(s) with no believable timestamp", undated
        )


def _build(run: list[MotionSample]) -> Trip | None:
    duration = run[-1].ts - run[0].ts
    if duration < MIN_TRIP_SECONDS:
        return None

    distance = 0.0
    moving_seconds = 0
    for current, following in zip(run, run[1:]):
        step = following.ts - current.ts
        if step <= 0:
            continue
        step = min(step, MAX_INTEGRATION_STEP_SECONDS)
        distance += current.speed_kmh * step / 3600.0
        moving_seconds += step

    if distance < MIN_TRIP_DISTANCE_KM:
        return None

    speeds = [s.speed_kmh for s in run]
    odometers = [s.odometer_km for s in run if s.odometer_km is not None]
    longs = [s.long_accel for s in run if s.long_accel is not None]
    lats = [abs(s.lat_accel) for s in run if s.lat_accel is not None]
    steers = [abs(s.steer_angle) for s in run if s.steer_angle is not None]

    return Trip(
        vin=run[0].vin,
        started_at=_iso(run[0].ts),
        ended_at=_iso(run[-1].ts),
        duration_seconds=duration,
        moving_seconds=moving_seconds,
        distance_km=round(distance, 3),
        max_speed_kmh=max(speeds),
        mean_moving_speed_kmh=(
            round(distance / (moving_seconds / 3600.0), 1) if moving_seconds else 0.0
        ),
        sample_count=len(run),
        odometer_start=odometers[0] if odometers else None,
        odometer_end=odometers[-1] if odometers else None,
        # Gear 3 was the only non-forward gear seen while moving.
        included_reverse=any(s.gear == 3 for s in run),
        max_long_accel=max(longs) if longs else None,
        min_long_accel=min(longs) if longs else None,
        max_lateral_accel=round(max(lats), 2) if lats else None,
        max_steer_angle=round(max(steers), 1) if steers else None,
    )


def find_trips(samples: Iterator[MotionSample]) -> list[Trip]:
    """
    Group moving samples into trips.

    Only moving samples are retained — about 110,000 in the measured month
    against 2.3 million rows — and they are sorted here, because a real export
    is not ordered across its part boundaries.

    **Grouped by VIN first**, for the same reason as the charging parser: one
    authorisation can cover two cars, and sorting both by timestamp alone would
    stitch them into trips that teleport between vehicles.
    """
    by_vehicle: dict[str | None, list[MotionSample]] = {}
    for sample in samples:
        if sample.speed_kmh > MOVING_SPEED_KMH:
            by_vehicle.setdefault(sample.vin, []).append(sample)

    trips: list[Trip] = []
    for vehicle_samples in by_vehicle.values():
        moving = sorted(vehicle_samples, key=lambda s: s.ts)
        run: list[MotionSample] = [moving[0]]

        for sample in moving[1:]:
            if sample.ts == run[-1].ts:
                continue
            if sample.ts - run[-1].ts > MAX_STOP_SECONDS:
                if built := _build(run):
                    trips.append(built)
                run = [sample]
            else:
                run.append(sample)

        if built := _build(run):
            trips.append(built)

    trips.sort(key=lambda t: t.started_at)
    return trips


def attach_energy(source: zipfile.ZipFile, trips: list[Trip]) -> list[Trip]:
    """
    Fill in each trip's energy and SoC from the power/energy dataset.

    A second streaming pass, rather than joining 2.3 million rows in memory:
    trips are few and sorted, so each power sample is placed by binary search on
    trip start times.
    """
    if not trips:
        return trips

    bounds = [
        (
            int(datetime.fromisoformat(t.started_at).timestamp()),
            int(datetime.fromisoformat(t.ended_at).timestamp()),
        )
        for t in trips
    ]
    starts = [b[0] for b in bounds]

    # index -> {ts: (volt, curr, soc, temp_max, temp_min)}, kept per trip and
    # reduced at the end.
    collected: dict[
        int, list[tuple[int, float | None, float | None, float | None, float | None, float | None]]
    ] = {i: [] for i in range(len(trips))}

    members = [
        info
        for info in source.infolist()
        if POWER_ENERGY_MARKER in info.filename and not info.is_dir()
    ]
    for info in members:
        with source.open(info) as handle:
            reader = csv.DictReader(io.TextIOWrapper(handle, "utf-8-sig", errors="replace"))
            for row in reader:
                # An undatable row cannot match a trip window either, so it is
                # dropped here without a second count — the window check below
                # would have excluded it anyway.
                ts = read_epoch(row.get("timer"))
                if ts is None:
                    continue
                index = bisect.bisect_right(starts, ts) - 1
                if index < 0 or ts > bounds[index][1]:
                    continue
                # Trips of different cars can overlap in time, so the VIN has to
                # match as well as the window.
                trip_vin = trips[index].vin
                if trip_vin is not None and (row.get("vin") or None) != trip_vin:
                    continue
                current = read_signal(row.get("bms_battcurr"))
                if current is not None and abs(current) > CURRENT_ABS_MAX:
                    current = None
                collected[index].append(
                    (
                        ts,
                        read_signal(row.get("bms_battvolt"), VOLT_INVALID),
                        current,
                        read_signal(row.get("ldcu_bms_soc_disp"), SOC_INVALID),
                        read_signal(row.get("bms_batttempmax_gb"), TEMP_INVALID),
                        read_signal(row.get("bms_batttempmin_gb"), TEMP_INVALID),
                    )
                )

    for index, trip in enumerate(trips):
        rows = sorted(collected[index], key=lambda r: r[0])
        if not rows:
            continue

        socs = [r[3] for r in rows if r[3] is not None]
        trip.soc_start = socs[0] if socs else None
        trip.soc_end = socs[-1] if socs else None

        energy = 0.0
        regen = 0.0
        covered = 0
        for (ts, volt, curr, _soc, _tmax, _tmin), (next_ts, _, _, _, _, _) in zip(
            rows, rows[1:]
        ):
            step = next_ts - ts
            if step <= 0:
                continue
            # A step longer than the integration clamp is a hole in the export,
            # not time we measured. It contributes its clamped seconds to the
            # integral (as it always has) but nothing to coverage, so a dropped
            # hour cannot pass itself off as sampled.
            if step <= MAX_INTEGRATION_STEP_SECONDS:
                covered += step
            step = min(step, MAX_INTEGRATION_STEP_SECONDS)
            if volt is None or curr is None:
                continue
            # Positive current is energy leaving the pack; negative is regen.
            delta = volt * curr / 1000.0 * step / 3600.0
            energy += delta
            if delta < 0:
                regen -= delta

        trip.energy_kwh = round(energy, 3)
        trip.regen_kwh = round(regen, 3)
        trip.energy_seconds = covered

        # Temperature rides along in the same pass. `mean` is the mean of each
        # sample's own min/max midpoint, weighted by how many samples had one —
        # a sleeping BMS reports nothing, and averaging over samples that
        # existed is the only honest denominator.
        temp_maxes = [r[4] for r in rows if r[4] is not None]
        temp_mins = [r[5] for r in rows if r[5] is not None]
        midpoints = [
            (r[4] + r[5]) / 2.0 for r in rows if r[4] is not None and r[5] is not None
        ]
        trip.pack_temp_max = max(temp_maxes) if temp_maxes else None
        trip.pack_temp_min = min(temp_mins) if temp_mins else None
        trip.pack_temp_mean = sum(midpoints) / len(midpoints) if midpoints else None

    return trips


def parse_trips(path: str) -> list[Trip]:
    """Read an export zip from disk and return its trips, energy included."""
    with zipfile.ZipFile(path) as source:
        return attach_energy(source, find_trips(iter_motion_samples(source)))


def parse_trips_bytes(data: bytes) -> list[Trip]:
    """Same, from an in-memory export."""
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        return attach_energy(source, find_trips(iter_motion_samples(source)))
