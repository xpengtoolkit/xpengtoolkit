"""
Turn an XPENG data export into charging sessions.

Everything here is derived from a real export (2026-09-01, one G6, 30 days at
1 Hz) rather than from documentation, because XPENG documents the payload
nowhere. `docs/xpeng-data-export.md` records the file layout; this module
records what the *values* mean. Four things were measured, and each one is a way
to get this wrong:

  * **Current is negative into the pack, and the sign must be kept.** Across
    186,766 charging samples of the measured month, `bms_battcurr` was always
    negative - but a charging window can still contain positive-current
    intervals (issue #73), which are discharge intervals inside it. Pack energy
    therefore integrates the signed `-V x I`: a reversal subtracts. Absolute
    current integrates throughput, not net energy: equal -10 A and +10 A
    intervals at 400 V add up to zero net, not to their sum.

  * **Charging is `ldcu_chrgpwr`, never the sign of the current.** Current also
    goes negative under regenerative braking — it does so in 21% of the
    non-charging samples with meaningful current. `ldcu_chrgpwr > 0` co-occurred
    with `esp_vehspd == 0` in 100% of 186,767 matched samples, so it is the
    reliable flag; regen cannot leak in through it.

  * **`ldcu_chrgpwr` is not pack power.** It ran a consistent 1.078x of
    `V x |I|` (p5 1.064, p95 1.204), so it is measured upstream of the battery.
    Both are reported: `energy_input_kwh` is roughly what the charger drew,
    `energy_dc_kwh` is what reached the cells. Reporting one as the other
    overstates or understates by about 8%.

  * **CAN sentinels are not readings.** Invalid signals arrive as all-ones:
    1023 on the 10-bit voltage, 255 on SoC, 215 on the temperatures, and 1638.3
    on the 14-bit range *and* on `ldcu_chrgpwr`. The whole row is sentinels at
    once — a measured glitch carried 1638.3 kW beside 255% SoC, 215 C and a
    1638.3 km range — so leaving any one of them in drags a session's peak or
    mean somewhere impossible. They are dropped, never clamped: a clamp turns
    1638.3 kW into a real-looking 650 kW DC charge on an AC session.

Front-motor columns (`ipuf_*`) were entirely empty on the measured car, which is
rear-drive. Nothing here depends on them.

Two columns are carried through rather than derived, because nothing else in the
export supplies them: `vmodel` (the OEM project code — see
`app/xpeng/model_codes.py`, and the only thing that names a car whose VIN Enode
masked) and `bms_battvolt` (pack level, kept as start/end/min/max/mean on the
session, not only in the curve). Tyre pressures live in the *status* dataset this
module does not read; `app/xpeng/tyres.py` has them.
"""

import csv
import io
import logging
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Iterator

from .isotime import read_epoch
from . import model_codes

logger = logging.getLogger(__name__)

# The dataset holding voltage, current, charge power, SoC and temperatures.
POWER_ENERGY_MARKER = "driving_power_energy"

# CAN "signal invalid" values. A reading at or above these is absence, not a
# measurement — see the module docstring.
VOLT_INVALID = 1023.0
SOC_INVALID = 255.0
TEMP_INVALID = 215.0
RANGE_INVALID = 1638.0
# No documented sentinel for current; this is a plausibility bound. The measured
# extreme was -231.7 A, and 1676.7 A appeared as an obvious invalid.
CURRENT_ABS_MAX = 1000.0

# Maximum plausible DC charge power in kW. XPENG's 800 V architecture can
# exceed 400 kW in the wild, and 650 kW leaves headroom for future peak-power
# packs. Anything at or above it is *absent*, not a reading: it is the all-ones
# sentinel (1638.3, the same one as `RANGE_INVALID`) or a watts-vs-kW unit
# mismatch. It must never be clamped to the ceiling — that is how a sentinel
# became a plausible-looking 650 kW peak on a 7 kW AC charge, fleet-wide.
CHARGE_POWER_KW_MAX = 650.0

# Charging is running when input power exceeds this. Deliberately just above
# zero: `ldcu_chrgpwr` is zero for 92% of samples and rises immediately on plug-in.
CHARGING_POWER_THRESHOLD_KW = 0.1

# A gap longer than this splits one session into two — unless the charge was
# evidently still running across it, see `_continues_across_gap`.
MAX_SAMPLE_GAP_SECONDS = 120

# **The export is not continuous.** A measured month (2026-09-01, one G6) held
# 2,304,798 of 2,566,000 seconds — 90% coverage, 71 hours missing in 62 gaps,
# some of them a whole clock hour. On 2026-08-14 the file jumps from 14:59:56 to
# 15:59:57 with `ldcu_chrgpwr` at 6.9 kW on both sides, the current steady at
# -11.6 A and SoC climbing 35% to 43%: the car was plugged in the whole time and
# XPENG simply did not send the hour.
#
# Splitting there produced two sessions of 6.2 and 28.2 kWh where one charge of
# about 35 kWh happened, and the hour's energy belonged to neither. So a gap
# this size or smaller does not split a charge when the evidence says the charge
# continued. Beyond it, a gap is long enough that the car could plausibly have
# finished, been driven and been plugged in again, and two sessions is the safer
# reading.
MAX_MERGEABLE_GAP_SECONDS = 7200

# Integrating across a gap would invent energy that was never delivered, so a
# gap contributes at most this much time.
MAX_INTEGRATION_STEP_SECONDS = 5

# Below this a "session" is a plug-in blip, not a charge worth recording.
MIN_SESSION_SECONDS = 60

# Peak input power above this is DC fast charging rather than AC.
# Fleet AC max is 11 kW, so anything above that is DC.
DC_FAST_THRESHOLD_KW = 12.0

# A pack-capacity estimate needs enough SoC movement to be meaningful; over a
# small delta the rounding in a whole-percent SoC dominates the answer.
MIN_SOC_GAIN_FOR_CAPACITY = 15.0

# How many points a stored charge curve keeps.
#
# The export is 1 Hz, so a six-hour AC charge is ~21,600 readings and storing
# them would put tens of megabytes per car-month into a database the IO notes
# already describe as tight. 240 is what a chart on a card can actually draw —
# past roughly one point per two pixels the extra rows are invisible — and it
# lands at ~8 KB per session in the columnar form below.
CURVE_MAX_POINTS = 240


def read_signal(raw: str | None, invalid_at: float | None = None) -> float | None:
    """
    Parse a CSV cell, returning None for blanks and CAN sentinels.

    Shared with trips.py — every numeric signal in an export goes through here,
    which is the single place a sentinel can be excluded once and for all.
    """
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if invalid_at is not None and value >= invalid_at:
        return None
    return value


@dataclass(frozen=True)
class PowerSample:
    """One 1 Hz reading, with sentinels already removed."""

    ts: int
    volt: float | None
    curr: float | None
    charge_power_kw: float | None
    soc: float | None
    temp_max: float | None
    temp_min: float | None
    range_km: float | None
    vin: str | None = None
    # The OEM project code from `vmodel`, not a model name. Present on every
    # row of every dataset; see `app/xpeng/model_codes.py` for why it matters
    # (it is the only thing in an export that names a car with a masked VIN).
    vmodel: str | None = None

    @property
    def is_charging(self) -> bool:
        return (self.charge_power_kw or 0.0) > CHARGING_POWER_THRESHOLD_KW

    @property
    def pack_power_kw(self) -> float | None:
        """Signed DC power into the pack: positive charging, negative discharge.

        Current is negative into the pack, so negate it (issue #73). The
        absolute value this used to take measured throughput, and overstated
        the net cell energy of a charging window that contained a discharge
        interval.
        """
        if self.volt is None or self.curr is None:
            return None
        return -self.volt * self.curr / 1000.0


@dataclass
class ChargingSession:
    """One charge, reconstructed from contiguous 1 Hz samples."""

    started_at: str
    ended_at: str
    duration_seconds: int
    sample_count: int
    vin: str | None = None
    # The export's OEM project code and the model name it decodes to, when we
    # can name it. `vmodel` is always kept raw so a later correction to the
    # decode table can be applied without re-reading the file — which matters,
    # because retention expires the zip.
    vmodel: str | None = None
    model_name: str | None = None
    soc_start: float | None = None
    soc_end: float | None = None
    # What the charger drew, integrated from ldcu_chrgpwr.
    energy_input_kwh: float = 0.0
    # Net energy into the cells, integrated from the signed pack power
    # (-V x I). A discharge interval inside a charging window subtracts.
    energy_dc_kwh: float = 0.0
    peak_power_kw: float = 0.0
    mean_power_kw: float = 0.0
    pack_temp_min: float | None = None
    pack_temp_max: float | None = None
    # Pack voltage across the charge. On an 800 V architecture the level itself
    # is the interesting part; the spread is a second-order health signal, which
    # is why the level is kept at both ends rather than only as a range.
    pack_volt_start: float | None = None
    pack_volt_end: float | None = None
    pack_volt_min: float | None = None
    pack_volt_max: float | None = None
    pack_volt_mean: float | None = None
    range_start_km: float | None = None
    range_end_km: float | None = None
    gaps: int = 0
    # Seconds inside the session for which the export sent nothing. Energy is
    # never integrated across these — see `_build` — so a session with a large
    # figure here has measured *less* than it happened.
    unmeasured_seconds: int = 0
    # The charge as it happened, downsampled — see build_curve. None when the
    # session is too short to have a shape worth drawing.
    curve: dict | None = None

    @property
    def soc_gain(self) -> float | None:
        if self.soc_start is None or self.soc_end is None:
            return None
        return self.soc_end - self.soc_start

    @property
    def is_dc_fast(self) -> bool:
        return self.peak_power_kw >= DC_FAST_THRESHOLD_KW

    @property
    def coverage(self) -> float:
        """
        Fraction of the charge the export actually described.

        Below 1.0 the energy figures are a *floor*, not a measurement: the
        missing seconds carried real current and their energy is in neither
        `energy_input_kwh` nor `energy_dc_kwh`. Anything deciding whether to
        trust these figures over another source's has to read this first.
        """
        if self.duration_seconds <= 0:
            return 1.0
        measured = self.duration_seconds - self.unmeasured_seconds
        return max(0.0, min(1.0, measured / self.duration_seconds))

    @property
    def efficiency(self) -> float | None:
        """Energy into the cells over energy drawn. Around 0.93 when measured."""
        if self.energy_input_kwh <= 0:
            return None
        return self.energy_dc_kwh / self.energy_input_kwh

    @property
    def implied_pack_kwh(self) -> float | None:
        """
        Usable pack capacity implied by this charge, or None if it cannot be
        said honestly.

        This is the one figure here that answers a question EVConduit already
        has — Enode reports XPENG capacities that match no real pack (see the
        battery-capacity note in CLAUDE.md), and a measured charge is evidence
        where a vendor field is not.

        Read it as an **upper bound**, not a measurement. Climate and battery
        conditioning draw from the same DC path while charging, so some of the
        energy counted never reached the cells; on the measured car the estimate
        ranged 83.7-105.3 kWh across nine sessions, the high outlier being a
        six-hour AC charge with plenty of time to run auxiliaries. The estimates
        from the largest SoC swings are the trustworthy ones, which is why
        callers should prefer sessions with the biggest `soc_gain` rather than
        averaging them all.
        """
        gain = self.soc_gain
        if gain is None or gain < MIN_SOC_GAIN_FOR_CAPACITY or self.energy_dc_kwh <= 0:
            return None
        return self.energy_dc_kwh / (gain / 100.0)

    def to_dict(self) -> dict:
        data = asdict(self)
        data.update(
            {
                "soc_gain": self.soc_gain,
                "is_dc_fast": self.is_dc_fast,
                "coverage": round(self.coverage, 4),
                "efficiency": self.efficiency,
                "implied_pack_kwh": self.implied_pack_kwh,
            }
        )
        return data


def _round(value: float | None, places: int) -> float | None:
    return None if value is None else round(value, places)


def _last(values: list[float]) -> float | None:
    return values[-1] if values else None


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def iter_power_samples(source: zipfile.ZipFile) -> Iterator[PowerSample]:
    """
    Stream the power/energy dataset out of an export.

    Reads member by member so the export's ~624 MB of CSV never lands in memory
    at once.
    """
    members = [
        info
        for info in source.infolist()
        if POWER_ENERGY_MARKER in info.filename and not info.is_dir()
    ]
    if not members:
        logger.warning("[XPENG parse] No %s member in the export", POWER_ENERGY_MARKER)

    undated = 0
    for info in members:
        with source.open(info) as handle:
            reader = csv.DictReader(io.TextIOWrapper(handle, "utf-8-sig", errors="replace"))
            for row in reader:
                ts = read_epoch(row.get("timer"))
                if ts is None:
                    undated += 1
                    continue
                current = read_signal(row.get("bms_battcurr"))
                if current is not None and abs(current) > CURRENT_ABS_MAX:
                    current = None
                yield PowerSample(
                    vin=(row.get("vin") or None),
                    vmodel=(row.get("vmodel") or None),
                    ts=ts,
                    volt=read_signal(row.get("bms_battvolt"), VOLT_INVALID),
                    curr=current,
                    charge_power_kw=read_signal(
                        row.get("ldcu_chrgpwr"), CHARGE_POWER_KW_MAX
                    ),
                    soc=read_signal(row.get("ldcu_bms_soc_disp"), SOC_INVALID),
                    temp_max=read_signal(row.get("bms_batttempmax_gb"), TEMP_INVALID),
                    temp_min=read_signal(row.get("bms_batttempmin_gb"), TEMP_INVALID),
                    range_km=read_signal(row.get("ldcu_dstbatdisp_dynamic"), RANGE_INVALID),
                )

    if undated:
        logger.warning(
            "[XPENG parse] Dropped %d row(s) with no believable timestamp", undated
        )


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def build_curve(samples: list[PowerSample]) -> dict | None:
    """
    The shape of the charge, small enough to keep forever.

    Two decisions are load-bearing:

      * **Columnar, not a list of objects.** Six parallel arrays of bare
        numbers cost about a quarter of what 240 `{"t":…,"kw":…}` objects cost,
        because the field names are written once rather than 240 times. The
        row lands in Postgres and the export zip it came from is expired by
        `retention.py`, so this is the only copy that survives — it has to be
        cheap enough to keep for every charge of every user.

      * **Buckets are averaged, not sampled.** Taking every Nth reading aliases:
        a 1 Hz feed thinned to one point a minute can miss the whole taper of a
        DC charge or, worse, land on a single spike and draw it as a plateau.
        The headline `peak_power_kw` is measured on the full-rate samples
        elsewhere, so the curve does not need to preserve extremes — it needs to
        preserve shape.

    SoC and temperature take the bucket's last reading rather than its mean:
    both move monotonically over a charge and a reader comparing the curve's
    final point against `soc_end` should see the same number.

    Time is seconds from the start of the session, not absolute stamps. It
    halves the size of the largest array and the caller already holds
    `started_at`.
    """
    if len(samples) < 2:
        return None

    stride = max(1, -(-len(samples) // CURVE_MAX_POINTS))  # ceil
    origin = samples[0].ts

    seconds: list[int] = []
    input_kw: list[float | None] = []
    soc: list[float | None] = []
    volt: list[float | None] = []
    amp: list[float | None] = []
    temp: list[float | None] = []

    for start in range(0, len(samples), stride):
        bucket = samples[start : start + stride]
        seconds.append(bucket[0].ts - origin)
        input_kw.append(
            _round(_mean([s.charge_power_kw for s in bucket if s.charge_power_kw is not None]), 2)
        )
        volt.append(_round(_mean([s.volt for s in bucket if s.volt is not None]), 1))
        # Current is negative into the pack; the curve carries the magnitude so
        # a chart does not have to know that to draw upwards.
        amp.append(_round(_mean([abs(s.curr) for s in bucket if s.curr is not None]), 1))
        soc.append(_last([s.soc for s in bucket if s.soc is not None]))
        temp.append(_last([s.temp_max for s in bucket if s.temp_max is not None]))

    return {
        "stride_seconds": stride,
        "t": seconds,
        "input_kw": input_kw,
        "soc": soc,
        "volt": volt,
        "amp": amp,
        "temp_max": temp,
    }


def _build(samples: list[PowerSample]) -> ChargingSession | None:
    """Reduce one run of contiguous charging samples to a session."""
    duration = samples[-1].ts - samples[0].ts
    if duration < MIN_SESSION_SECONDS:
        return None

    socs = [s.soc for s in samples if s.soc is not None]
    temps_max = [s.temp_max for s in samples if s.temp_max is not None]
    temps_min = [s.temp_min for s in samples if s.temp_min is not None]
    ranges = [s.range_km for s in samples if s.range_km is not None]
    powers = [s.charge_power_kw for s in samples if s.charge_power_kw is not None]
    volts = [s.volt for s in samples if s.volt is not None]
    # First non-empty code wins: `vmodel` is constant for a car, and on a
    # two-car export each VIN's run carries its own.
    vmodel = next((s.vmodel for s in samples if s.vmodel), None)

    energy_input = 0.0
    energy_dc = 0.0
    gaps = 0
    unmeasured = 0
    for current_sample, next_sample in zip(samples, samples[1:]):
        step = next_sample.ts - current_sample.ts
        if step > MAX_INTEGRATION_STEP_SECONDS:
            gaps += 1
            # What the integration is about to refuse to count. Energy is never
            # invented across a hole, so this is the time whose energy is
            # missing from the totals — reported rather than swallowed.
            unmeasured += step - MAX_INTEGRATION_STEP_SECONDS
            step = MAX_INTEGRATION_STEP_SECONDS
        if step <= 0:
            continue
        if current_sample.charge_power_kw:
            energy_input += current_sample.charge_power_kw * step / 3600.0
        if (pack := current_sample.pack_power_kw) is not None:
            energy_dc += pack * step / 3600.0

    return ChargingSession(
        vin=samples[0].vin,
        vmodel=vmodel,
        model_name=model_codes.decode(vmodel),
        started_at=_iso(samples[0].ts),
        ended_at=_iso(samples[-1].ts),
        duration_seconds=duration,
        sample_count=len(samples),
        soc_start=socs[0] if socs else None,
        soc_end=socs[-1] if socs else None,
        energy_input_kwh=round(energy_input, 3),
        energy_dc_kwh=round(energy_dc, 3),
        peak_power_kw=round(max(powers), 2) if powers else 0.0,
        mean_power_kw=round(energy_input / (duration / 3600.0), 2) if duration else 0.0,
        pack_temp_min=min(temps_min) if temps_min else None,
        pack_temp_max=max(temps_max) if temps_max else None,
        pack_volt_start=round(volts[0], 1) if volts else None,
        pack_volt_end=round(volts[-1], 1) if volts else None,
        pack_volt_min=round(min(volts), 1) if volts else None,
        pack_volt_max=round(max(volts), 1) if volts else None,
        pack_volt_mean=round(_mean(volts), 1) if volts else None,
        range_start_km=ranges[0] if ranges else None,
        range_end_km=ranges[-1] if ranges else None,
        gaps=gaps,
        unmeasured_seconds=unmeasured,
        curve=build_curve(samples),
    )


def _continues_across_gap(
    before: PowerSample, after: PowerSample, idle_minutes: frozenset[int]
) -> bool:
    """
    Whether one charge ran through a hole in the export, or two charges sit
    either side of it.

    **The hole must actually be a hole.** This is the test that matters, and
    getting it wrong merged a slow AC charge with a DC charge two hours later
    on a real account, because the car being driven in between was invisible:
    the caller has already filtered to charging samples, so "was it charging on
    both sides" is true by construction and answers nothing. `idle_minutes`
    carries the minutes in which a *non-charging* sample was seen, so a gap with
    any of them inside it is a car that stopped charging — parked, driven, or
    finished — and not an export that dropped rows.

    Then two corroborations, both required:

      * **The battery did not fall.** If the car had finished, been unplugged
        and driven, SoC would be lower on the far side. On the measured export
        every one of the five whole-hour holes had SoC *higher* afterwards — 35
        to 43, 24 to 32, 45 to 53 — a car that carried on charging.

      * **SoC is known on both sides.** Absence of evidence does not license a
        merge; without both readings there is nothing corroborating the hole and
        the safe reading is two charges.

    Past MAX_MERGEABLE_GAP_SECONDS nothing merges regardless: a hole that long
    could hide anything, whatever the samples either side of it say.
    """
    gap = after.ts - before.ts
    if gap > MAX_MERGEABLE_GAP_SECONDS:
        return False
    # Any observed non-charging minute strictly inside the gap means the car
    # was there and not charging, so this is an interruption, not a hole.
    if any(minute in idle_minutes for minute in range(before.ts // 60 + 1, after.ts // 60)):
        return False
    if before.soc is None or after.soc is None:
        return False
    return after.soc >= before.soc


def find_charging_sessions(samples: Iterable[PowerSample]) -> list[ChargingSession]:
    """
    Group charging samples into sessions.

    Only charging samples are held, so memory stays proportional to time spent
    charging rather than to the export — about 187,000 samples in the measured
    month against 2.3 million rows.

    The rows are sorted here rather than assumed sorted: a real export was out
    of order across its part boundaries, with one backwards step of 20 hours and
    160 duplicate timestamps.

    **Samples are grouped by VIN before segmenting.** A household with two
    XPENGs authorises once and gets both cars in one export; sorting the lot by
    timestamp alone would interleave them and invent sessions that jump between
    vehicles.
    """
    by_vehicle: dict[str | None, list[PowerSample]] = {}
    # Minutes in which a non-charging sample was seen, per car. Minute buckets
    # rather than seconds because this only ever answers "was the car observed
    # here at all": a month is ~43,000 buckets against 2.3 million samples, so
    # the whole stream stays summarised in a few hundred kilobytes.
    idle_minutes: dict[str | None, set[int]] = {}
    for sample in samples:
        if sample.is_charging:
            by_vehicle.setdefault(sample.vin, []).append(sample)
        else:
            idle_minutes.setdefault(sample.vin, set()).add(sample.ts // 60)

    sessions: list[ChargingSession] = []
    for vin, vehicle_samples in by_vehicle.items():
        idle = frozenset(idle_minutes.get(vin, ()))
        charging = sorted(vehicle_samples, key=lambda s: s.ts)
        run: list[PowerSample] = [charging[0]]

        for sample in charging[1:]:
            if sample.ts == run[-1].ts:
                continue  # duplicate timestamp across a part boundary
            if sample.ts - run[-1].ts > MAX_SAMPLE_GAP_SECONDS and not _continues_across_gap(
                run[-1], sample, idle
            ):
                if built := _build(run):
                    sessions.append(built)
                run = [sample]
            else:
                run.append(sample)

        if built := _build(run):
            sessions.append(built)

    sessions.sort(key=lambda s: s.started_at)
    return sessions


def parse_export(path: str) -> list[ChargingSession]:
    """Read an export zip from disk and return its charging sessions."""
    with zipfile.ZipFile(path) as source:
        return find_charging_sessions(iter_power_samples(source))


def parse_export_bytes(data: bytes) -> list[ChargingSession]:
    """
    Same, from an in-memory export.

    The pipeline already holds the downloaded bytes, so this avoids writing a
    temporary file only to read it straight back.
    """
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        return find_charging_sessions(iter_power_samples(source))
