"""Backfill trips and charges from an XPENG Data Act export.

The panel records from the moment it is enabled; a Data Act ZIP is the only way
to see the month before that. The owner requests it at `xpeng.com/data-act` (a
web form, not the app API), downloads the ZIP, and this module turns it into the
same rows the recorder writes.

Two rules shape everything:

* **Live data wins.** A ZIP that overlaps the locally recorded period is not
  imported over it. Every export row whose end is after the oldest local sample
  is skipped, so a backfill only fills the gap before recording began and can
  never duplicate or overwrite a drive the car actually reported to us.
* **The file is read twice, not held twice.** The parser streams one zip member
  at a time; the 23 MB archive is opened for trips and again for charges rather
  than loaded into memory beside the integration.

The parsing itself is the vendored EVConduit pipeline in `cardata_export/`:
every threshold there was measured against a real month and is not re-derived
here. The export has no GPS, so backfilled trips carry no track; live trips
keep theirs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import threading
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping

from . import (
    cardata_analytics,
    cardata_derive,
    cardata_evconduit,
    cardata_gps,
    cardata_store,
)
from .cardata_export import export_vins, parse_archive, parse_export, parse_trips
from .cardata_export.isotime import parse_iso

_LOGGER = logging.getLogger(__name__)

#: Seconds between folder scans. A monthly ZIP does not need a busy watcher.
SCAN_INTERVAL_SECONDS = 900

#: How often to ask EVConduit's data API for new export files. Exports are T-1,
#: so a few hours is responsive without spending the per-key rate limit.
EVCONDUIT_INTERVAL_SECONDS = 6 * 3600

#: Meta keys in the store.
_WATERMARK_KEY = "evconduit_watermark"
_SEEN_KEY = "evconduit_seen"

#: A charge below this is a plug-in blip, not a session. The same floor the live
#: pipeline uses; on the measured November ZIP it drops 11 of 54 "sessions".
MIN_IMPORT_CHARGE_KWH = 0.3

#: A hard cap on an uploaded file. The measured archive is ~23 MB; this leaves
#: room for several months without letting a stray upload fill the disk.
MAX_UPLOAD_BYTES = 250 * 1024 * 1024

STATUS_IDLE = "idle"
STATUS_PARSING = "parsing"

#: Files younger than this that are not a readable zip are assumed to still be
#: arriving (a Drive/sync copy) and are left for the next scan, not failed.
PARTIAL_FILE_GRACE_SECONDS = 900

_DATE_IN_NAME = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?")


def export_date(filename: str, tz: timezone) -> date | None:
    """The export's date from its filename, or None when it has none.

    XPENG names downloads `YYYY-MM-DD-HHMM-<id>.zip`; a monthly archive can be
    `YYYY-MM.zip`. The date is the window's **end**, which is all the coverage
    check needs.
    """
    match = _DATE_IN_NAME.search(os.path.basename(filename))
    if match is None:
        return None
    year, month, day = match.groups()
    try:
        if day is None:
            # A month-only name covers through the end of that month.
            first_next = date(int(year) + (int(month) == 12), 1 if month == "12" else int(month) + 1, 1)
            return first_next - timedelta(days=1)
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


# ── mapping ─────────────────────────────────────────────────


def _epoch(value: str | None) -> int | None:
    stamp = parse_iso(value)
    return int(stamp.timestamp()) if stamp is not None else None


def _mask_vin(vin: str) -> str:
    """A VIN for an error message: at most the first 11 characters shown."""
    return vin[:11] + "*" * max(0, len(vin) - 11)


def _vin_matches(source: str, destination: str) -> bool:
    """Whether an export VIN identifies the destination car (issue #68).

    Case-insensitive. A masked export VIN (``*`` or ``?`` at its hidden
    positions) matches when every visible character agrees with the
    destination; a full VIN has to be equal. Empty or different-length values
    never match.
    """
    source = source.strip().upper()
    destination = destination.strip().upper()
    if not source or not destination or len(source) != len(destination):
        return False
    return all(
        have == want or have in "*?"
        for have, want in zip(source, destination)
    )


def trip_row(trip, vin: str) -> dict[str, Any] | None:
    """One exported trip in the shape the store writes."""
    started = _epoch(trip.started_at)
    ended = _epoch(trip.ended_at)
    if started is None or ended is None or ended <= started:
        return None
    return {
        "id": f"export:trip:{vin}:{started}",
        "vin": vin,
        "started_at": started,
        "ended_at": ended,
        "distance_km": round(float(trip.distance_km or 0.0), 3),
        "duration_s": int(trip.duration_seconds or 0),
        "moving_s": int(trip.moving_seconds or 0),
        "energy_kwh": round(float(trip.energy_kwh or 0.0), 3),
        "soc_start": trip.soc_start,
        "soc_end": trip.soc_end,
        "odometer_start": trip.odometer_start,
        "odometer_end": trip.odometer_end,
        "max_speed_kmh": trip.max_speed_kmh,
        "avg_speed_kmh": trip.mean_moving_speed_kmh,
        "start_lat": None,
        "start_lon": None,
        "end_lat": None,
        "end_lon": None,
        # The export has no track of its own; live trips are the ones with GPS.
        "points": 0,
        "regen_kwh": trip.regen_kwh,
        "pack_temp_min": trip.pack_temp_min,
        "pack_temp_max": trip.pack_temp_max,
        "pack_temp_mean": trip.pack_temp_mean,
        "energy_coverage": round(trip.energy_coverage, 4),
        "max_long_accel": trip.max_long_accel,
        "min_long_accel": trip.min_long_accel,
        "max_lateral_accel": trip.max_lateral_accel,
        "max_steer_angle": trip.max_steer_angle,
    }


def charge_row(charge, vin: str) -> dict[str, Any] | None:
    """One exported charge in the shape the store writes.

    ``energy_dc_kwh`` is the energy that reached the cells, which is what the
    live recorder's state-of-charge estimate also describes. ``energy_input_kwh``
    (what the charger drew) is deliberately not used here: mixing the two would
    put a consistent ~8% step in the history at the join.
    """
    started = _epoch(charge.started_at)
    ended = _epoch(charge.ended_at)
    if started is None or ended is None or ended <= started:
        return None
    return {
        "id": f"export:charge:{vin}:{started}",
        "vin": vin,
        "started_at": started,
        "ended_at": ended,
        "energy_kwh": round(float(charge.energy_dc_kwh or 0.0), 3),
        "soc_start": charge.soc_start,
        "soc_end": charge.soc_end,
        "range_start_km": charge.range_start_km,
        "range_end_km": charge.range_end_km,
        "peak_power_kw": charge.peak_power_kw,
        "avg_power_kw": charge.mean_power_kw,
        "duration_s": int(charge.duration_seconds or 0),
        "is_dc": 1 if charge.is_dc_fast else 0,
        "odometer_km": None,
        "cost": None,
        "currency": None,
        "start_lat": None,
        "start_lon": None,
        # The export measures the charge; only a live charge without power is
        # an estimate.
        "estimated": 0,
        "energy_input_kwh": round(float(charge.energy_input_kwh or 0.0), 3),
        "pack_volt_start": charge.pack_volt_start,
        "pack_volt_end": charge.pack_volt_end,
        "pack_volt_min": charge.pack_volt_min,
        "pack_volt_max": charge.pack_volt_max,
        "pack_volt_mean": charge.pack_volt_mean,
        "pack_temp_min": charge.pack_temp_min,
        "pack_temp_max": charge.pack_temp_max,
        "coverage": round(charge.coverage, 4),
        "implied_pack_kwh": (
            round(charge.implied_pack_kwh, 1)
            if charge.implied_pack_kwh is not None else None
        ),
    }


def charge_curve(charge, row: dict[str, Any]) -> list[dict[str, Any]]:
    """The stored taper, from the export's columnar curve."""
    curve = getattr(charge, "curve", None)
    if not isinstance(curve, dict):
        return []
    seconds = curve.get("t") or []
    power = curve.get("input_kw") or []
    soc = curve.get("soc") or []
    points: list[dict[str, Any]] = []
    for index, offset in enumerate(seconds):
        try:
            ts = int(row["started_at"]) + int(offset)
        except (TypeError, ValueError):
            continue
        points.append({
            "ts": ts,
            "power_kw": power[index] if index < len(power) else None,
            "soc": soc[index] if index < len(soc) else None,
        })
    return points


def _before_live(row: dict[str, Any], live_since: int | None) -> bool:
    """Whether an export row predates local recording.

    Equal end/live-since is allowed: a drive that ended exactly when the first
    sample was taken has no overlap in practice.
    """
    if live_since is None:
        return True
    return int(row["ended_at"]) <= int(live_since)


def _contains(outer: Mapping[str, Any], inner: Mapping[str, Any]) -> bool:
    """Whether *outer* covers every second of the event *inner* describes."""
    return (
        int(outer["started_at"]) <= int(inner["started_at"])
        and int(outer["ended_at"]) >= int(inner["ended_at"])
    )


def _export_choice(
    conn, table: str, vin: str, row: Mapping[str, Any]
) -> tuple[str, list[dict[str, Any]]]:
    """What to do with one parsed export row (issues #70 and #72).

    For one car, two sessions in the same table whose intervals overlap are the
    same event seen in two exports (drives cannot overlap one another, nor can
    charges). The fuller record wins, whatever the import order:

    * no overlapping export row -> ``("insert", [])``;
    * the new row covers every existing one (the same interval included) ->
      ``("replace", existing)``;
    * an existing row covers the new one (a contained prefix or suffix) ->
      ``("skip", [])``; the full row is kept;
    * intervals overlap without either containing the other -> ``("conflict",
      existing)``; nothing is deleted, and the caller reports the conflict.

    The old rule matched by start instant within 120 s and deleted whatever was
    there, so a shorter export imported last could replace a complete session.
    """
    existing = [
        dict(found)
        for found in conn.execute(
            f"SELECT * FROM {table} WHERE vin = ? AND origin = 'export' "
            "AND started_at < ? AND ended_at > ? ORDER BY started_at, ended_at",
            (vin, int(row["ended_at"]), int(row["started_at"])),
        ).fetchall()
    ]
    if not existing:
        return "insert", []
    if all(_contains(row, old) for old in existing):
        return "replace", existing
    if any(_contains(old, row) for old in existing) and not any(
        _contains(row, old) for old in existing
    ):
        return "skip", []
    return "conflict", existing


def _rebuild_daily(
    conn, vin: str, tz: timezone, first_epoch: int, last_epoch: int
) -> None:
    first_day = cardata_derive.local_day(first_epoch, tz)
    last_day = cardata_derive.local_day(last_epoch, tz)
    start, end = cardata_analytics.epoch_bounds(first_day, last_day, tz)
    trips = cardata_store.trips_between(conn, vin, start, end)
    charges = cardata_store.charges_between(conn, vin, start, end)
    rows = cardata_derive.daily_rows(trips, charges, vin=vin, tz=tz)
    cardata_store.replace_daily(conn, vin, first_day, last_day, rows)


def import_zip(
    path: str,
    *,
    store_path: str,
    vin: str,
    tz: timezone,
    live_since: int | None = None,
) -> dict[str, Any]:
    """Import one ZIP. Blocking; the runner calls it on its own thread."""
    started = time.time()
    filename = os.path.basename(path)
    digest = _digest(path)
    result: dict[str, Any] = {
        "filename": filename, "digest": digest, "trips": 0, "charges": 0,
        "skipped": 0, "archive": 0, "seconds": 0.0, "error": None,
    }
    try:
        with cardata_store.opened(store_path) as conn:
            if cardata_store.import_seen(conn, digest):
                result["seconds"] = round(time.time() - started, 2)
                result["duplicate_of"] = filename
                return result
        # Issue #68: every driving dataset has to name this car. The check
        # runs before any row is written (and before a successful import
        # receipt is recorded), so a mixed or foreign archive cannot put
        # another vehicle's trips, charges or samples under this VIN.
        source_vins = export_vins(path)
        mismatched = sorted(
            value for value in source_vins if not _vin_matches(value, vin)
        )
        if mismatched:
            raise ValueError(
                "the export belongs to another vehicle ("
                + ", ".join(_mask_vin(value) for value in mismatched)
                + "), not " + _mask_vin(vin)
                + "; refusing to import it for this vehicle"
            )
        trips = parse_trips(path)
        charges = parse_export(path)
    except Exception as err:  # noqa: BLE001 - a bad file is a recorded failure
        result["error"] = f"{type(err).__name__}: {err}"
        result["error_type"] = type(err).__name__
        result["seconds"] = round(time.time() - started, 2)
        with cardata_store.opened(store_path) as conn:
            cardata_store.record_import(
                conn, filename=filename, imported_at=int(time.time()),
                trips=0, charges=0, skipped=0, archive=0,
                seconds=result["seconds"], error=result["error"], digest=digest,
            )
        return result

    with cardata_store.opened(store_path) as conn:
        if live_since is None:
            live_since = cardata_store.oldest_sample(conn, vin)
        conflicts = 0
        trip_rows: list[dict[str, Any]] = []
        replaced_trips: list[str] = []
        skipped = 0
        for trip in trips:
            row = trip_row(trip, vin)
            if row is None:
                skipped += 1
            elif not _before_live(row, live_since):
                skipped += 1
            else:
                action, existing = _export_choice(conn, "trips", vin, row)
                if action == "insert":
                    trip_rows.append(row)
                elif action == "replace":
                    replaced_trips.extend(old["id"] for old in existing)
                    trip_rows.append(row)
                elif action == "conflict":
                    conflicts += 1
                    skipped += 1
                else:  # an existing row contains this shorter one
                    skipped += 1

        charge_rows: list[dict[str, Any]] = []
        replaced_charges: list[str] = []
        curves: dict[str, list[dict[str, Any]]] = {}
        for charge in charges:
            row = charge_row(charge, vin)
            if row is None:
                skipped += 1
            elif float(row["energy_kwh"] or 0.0) < MIN_IMPORT_CHARGE_KWH:
                skipped += 1
            else:
                # A measured charge imported after a live session is better
                # than the app's lagging state of charge, so it supersedes the
                # live row instead of being skipped at the live boundary.
                action, existing = _export_choice(conn, "charges", vin, row)
                if action in ("skip", "conflict"):
                    if action == "conflict":
                        conflicts += 1
                    skipped += 1
                    continue
                if action == "replace":
                    # Issue #70: a manual price on the row being replaced (a
                    # saved zero included) moves with the session. Two different
                    # manual prices are a conflict, not a silent pick.
                    manual = {
                        (old["cost"], old["currency"])
                        for old in existing
                        if old["cost"] is not None
                    }
                    if len(manual) > 1:
                        conflicts += 1
                        skipped += 1
                        continue
                    if manual:
                        row["cost"], row["currency"] = next(iter(manual))
                    replaced_charges.extend(old["id"] for old in existing)
                charge_rows.append(row)
                curves[row["id"]] = charge_curve(charge, row)

        if replaced_trips:
            cardata_store.delete_export_trips(conn, vin, replaced_trips)
        if replaced_charges:
            cardata_store.delete_export_charges(conn, vin, replaced_charges)
        cardata_store.upsert_export_trips(conn, trip_rows)
        cardata_store.upsert_export_charges(conn, charge_rows, curves)
        superseded, live_conflicts = cardata_store.supersede_live_charges(
            conn, vin, charge_rows
        )
        conflicts += live_conflicts
        if superseded:
            _LOGGER.info(
                "XPENG cardata: %s measured export charge(s) replaced live estimates",
                superseded,
            )
        if conflicts:
            _LOGGER.warning(
                "XPENG cardata: %s import kept the existing rows on %s overlapping "
                "conflict(s)",
                filename,
                conflicts,
            )
        # Release the write transaction before the archive pass: that pass
        # streams a 500 MB CSV and must not hold the recorder's writer out.
        conn.commit()

        # Every remaining signal, one row per minute per dataset. Kept for the
        # questions the session tables cannot answer; the JSON is the original
        # CSV row, so no field is lost to a schema decision made today.
        archive = 0
        batch: list[tuple[str, int, str, str]] = []
        archive_stream = parse_archive(path, cutoff=live_since)
        while True:
            try:
                dataset, ts, row = next(archive_stream)
            except StopIteration:
                break
            except Exception as err:  # noqa: BLE001 - a replaced/truncated file
                result["archive_error"] = f"{type(err).__name__}: {err}"
                break
            batch.append((
                vin, ts, dataset,
                json.dumps(
                    {key: value for key, value in row.items() if key != "vin"},
                    ensure_ascii=False, separators=(",", ":"),
                ),
            ))
            if len(batch) >= 2000:
                archive += cardata_store.insert_export_samples(conn, batch)
                conn.commit()
                batch.clear()
        if batch:
            archive += cardata_store.insert_export_samples(conn, batch)
        result["archive"] = archive
        if trip_rows or charge_rows:
            first = min(row["started_at"] for row in trip_rows + charge_rows)
            last = max(row["ended_at"] for row in trip_rows + charge_rows)
            _rebuild_daily(conn, vin, tz, first, last)
        result.update(
            trips=len(trip_rows), charges=len(charge_rows), skipped=skipped,
            conflicts=conflicts,
        )
        result["seconds"] = round(time.time() - started, 2)
        cardata_store.record_import(
            conn, filename=filename, imported_at=int(time.time()),
            trips=len(trip_rows), charges=len(charge_rows), skipped=skipped,
            archive=result.get("archive", 0),
            seconds=result["seconds"],
            error=result.get("archive_error"), digest=digest,
        )
    return result


def _digest(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


# ── the folder watcher ──────────────────────────────────────


class CardataImporter:
    """Watch a folder for ZIPs and import them on a background thread.

    The folder is the sync point for Google Drive: an `rclone copy` (or any
    other sync) drops exports into it and the next scan imports whatever is
    there, moving each file into `imported/` or `failed/`. Uploads arrive on the
    same queue, so there is exactly one parser and one place that writes.
    """

    def __init__(
        self,
        *,
        store_path: str,
        vin: str,
        directory: str,
        tz: timezone,
        gps_db: str | None = None,
        gps_device: str | None = None,
        evconduit_enabled: bool = False,
        evconduit_url: str = cardata_evconduit.DEFAULT_BASE_URL,
        evconduit_key: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        self.store_path = store_path
        self.vin = vin
        self.directory = directory
        self.tz = tz
        self.gps_db = gps_db
        self.gps_device = gps_device
        self._gps_last: dict[str, Any] | None = None
        self.evconduit_enabled = bool(evconduit_enabled)
        self.evconduit_url = evconduit_url
        self.evconduit_key = (evconduit_key or "").strip() or None
        self.user_agent = user_agent or cardata_evconduit.DEFAULT_USER_AGENT
        self._evconduit_last: dict[str, Any] | None = None
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._status = STATUS_IDLE
        self._current: str | None = None
        self._last_error: str | None = None
        self._imported = 0
        self._scan_requested = True

    # lifecycle

    def start(self) -> None:
        try:
            os.makedirs(self.directory, exist_ok=True)
        except OSError:
            # A Container install has no /share. Keep the feature working by
            # falling back beside the database, which is always writable.
            self.directory = os.path.join(
                os.path.dirname(self.store_path), "imports"
            )
            os.makedirs(self.directory, exist_ok=True)
        os.makedirs(os.path.join(self.directory, "imported"), exist_ok=True)
        os.makedirs(os.path.join(self.directory, "failed"), exist_ok=True)
        os.makedirs(os.path.join(self.directory, "covered"), exist_ok=True)
        self._thread = threading.Thread(
            target=self._run, name=f"xpeng-cardata-import-{self.vin}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def submit(self, path: str) -> None:
        self._queue.put(path)

    def attach_gps(self) -> dict[str, Any] | None:
        """Attach GPSLogger tracks to backfilled trips. Safe to call any time."""
        if not self.gps_db:
            return None
        try:
            result = cardata_gps.attach_tracks(
                store_path=self.store_path,
                vin=self.vin,
                gps_path=self.gps_db,
                device=self.gps_device,
            )
        except Exception as err:  # noqa: BLE001 - GPS is an optional enrichment
            _LOGGER.warning("XPENG cardata GPS attach failed: %s", err)
            return None
        self._gps_last = result
        if result.get("attached"):
            _LOGGER.info(
                "XPENG cardata: attached GPSLogger tracks to %s trip(s)",
                result["attached"],
            )
        return result

    def pull_evconduit(self) -> dict[str, Any] | None:
        """Ask EVConduit for new export files and import any that are new.

        The API key is only used for the listing; each file is fetched through
        its short-lived signed URL, which needs no credential. Files whose
        rolling window is already covered are never downloaded.
        """
        if not self.evconduit_enabled or not self.evconduit_key:
            return None
        result: dict[str, Any] = {
            "checked": 0, "downloaded": 0, "skipped": 0, "error": None,
            "incomplete": False, "unresolved": 0, "pages": 0,
        }
        base = cardata_evconduit.normalize_base(self.evconduit_url)
        try:
            with cardata_store.opened(self.store_path) as conn:
                watermark = cardata_store.get_meta(conn, _WATERMARK_KEY)
                raw_seen = cardata_store.get_meta(conn, _SEEN_KEY) or "[]"
            if not watermark:
                start = datetime.now(tz=timezone.utc) - timedelta(
                    days=cardata_evconduit.INITIAL_LOOKBACK_DAYS
                )
                watermark = start.strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                seen = set(json.loads(raw_seen))
            except (TypeError, ValueError):
                seen = set()
        except Exception as err:  # noqa: BLE001 - store trouble is reported
            result["error"] = f"{type(err).__name__}: {err}"
            self._evconduit_last = {**result, "at": int(time.time())}
            return result

        cursor: str | None = None
        seen_items: list[cardata_evconduit.ExportFile] = []
        # Downloadable items whose download/import failed. The watermark may
        # not pass them: they stay discoverable so the next pull retries them
        # (issue #75). Successful ids are in `seen` and are not downloaded again.
        unresolved: list[cardata_evconduit.ExportFile] = []
        complete = True
        used_cursors: set[str | None] = {None}
        pages = 0
        while pages < cardata_evconduit.MAX_PAGES:
            try:
                items, has_more, next_cursor = cardata_evconduit.fetch_page(
                    base,
                    self.evconduit_key,
                    updated_since=watermark,
                    cursor=cursor,
                    user_agent=self.user_agent,
                )
            except cardata_evconduit.EvconduitError as err:
                result["error"] = str(err)
                complete = False
                break
            pages += 1
            seen_items.extend(items)
            result["checked"] += len(items)

            for item in cardata_evconduit.choose(items):
                if item.id in seen:
                    # Only an item whose import succeeded is put in `seen`, so
                    # this is an exact repeat, not a coverage guess (issue #71).
                    result["skipped"] += 1
                    continue

                target = os.path.join(
                    self.directory, f".evconduit-{item.id}.part"
                )
                final = os.path.join(self.directory, f"evconduit-{item.id}.zip")
                try:
                    cardata_evconduit.download(
                        item.download_url or "",
                        target,
                        user_agent=self.user_agent,
                    )
                    os.replace(target, final)
                except cardata_evconduit.EvconduitError as err:
                    result["error"] = str(err)
                    unresolved.append(item)
                    try:
                        os.unlink(target)
                    except OSError:
                        pass
                    continue
                except OSError as err:
                    result["error"] = f"{type(err).__name__}: {err}"
                    unresolved.append(item)
                    continue

                # The normal import path moves the file and attaches GPS.
                # Issue #71: a failed import must not be marked seen; the next
                # pull retries it rather than treating it as covered.
                if self._process(final):
                    seen.add(item.id)
                    result["downloaded"] += 1
                else:
                    result["error"] = (
                        result["error"]
                        or self._last_error
                        or f"import failed for {item.id}"
                    )
                    unresolved.append(item)

            if not has_more:
                break
            if not next_cursor:
                complete = False
                result["error"] = result["error"] or (
                    "EVConduit listing incomplete: has_more without a cursor"
                )
                break
            if next_cursor in used_cursors:
                complete = False
                result["error"] = result["error"] or (
                    "EVConduit listing incomplete: cursor repeated"
                )
                break
            used_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            # The while ended because the fixed page cap was reached while the
            # API still had more pages. Unseen rows may lie beyond it.
            complete = False
            result["error"] = result["error"] or (
                "EVConduit listing incomplete: page limit reached"
            )

        result["pages"] = pages
        result["incomplete"] = not complete
        result["unresolved"] = len(unresolved)

        new_watermark: str | None = None
        if complete:
            new_watermark = cardata_evconduit.watermark_after(seen_items)
            if unresolved:
                # Cap the boundary just before the oldest unresolved file so
                # that file is returned again. A file without a usable
                # timestamp holds the existing boundary (no progress).
                if any(
                    cardata_evconduit.parse_utc(item.updated_at) is None
                    for item in unresolved
                ):
                    new_watermark = None
                    cap = None
                else:
                    cap = cardata_evconduit.watermark_before(unresolved)
                if cap is None:
                    new_watermark = None
                else:
                    candidate = cardata_evconduit.parse_utc(new_watermark)
                    cap_dt = cardata_evconduit.parse_utc(cap)
                    if candidate is None or cap_dt < candidate:
                        new_watermark = cap
            current_dt = cardata_evconduit.parse_utc(watermark)
            new_dt = cardata_evconduit.parse_utc(new_watermark)
            if new_dt is None or (
                current_dt is not None and new_dt <= current_dt
            ):
                # Never move the stored boundary backwards, and do not write a
                # no-op. A partial traversal writes no boundary at all.
                new_watermark = None
        # else: hold the existing watermark until every page was enumerated.
        try:
            with cardata_store.opened(self.store_path) as conn:
                if new_watermark:
                    cardata_store.set_meta(conn, _WATERMARK_KEY, new_watermark)
                cardata_store.set_meta(
                    conn, _SEEN_KEY, json.dumps(sorted(seen)[-500:])
                )
        except Exception as err:  # noqa: BLE001
            result["error"] = result["error"] or f"{type(err).__name__}: {err}"

        result["at"] = int(time.time())
        self._evconduit_last = result
        if result["downloaded"]:
            _LOGGER.info(
                "XPENG cardata: pulled %s export(s) from EVConduit",
                result["downloaded"],
            )
        if result["error"]:
            _LOGGER.warning("XPENG cardata EVConduit pull: %s", result["error"])
        return result

    def request_scan(self) -> None:
        # Wake the thread as well as flag the scan: the loop otherwise sleeps
        # for up to five seconds on an idle queue, and "Scan now" should not.
        self._scan_requested = True
        self._queue.put("")

    # reporting

    @property
    def stats(self) -> dict[str, Any]:
        pending = 0
        history_available = True
        history_error: str | None = None
        try:
            with cardata_store.opened_read(self.store_path) as conn:
                # The history is a list of import runs, newest run first. It used
                # to be capped at 10, which showed only the last batch - in one
                # real folder that was nine September files and hid October to
                # December behind them.
                history = cardata_store.imports_recent(conn, 50)
                imports_total = cardata_store.imports_total(conn)
                imported_trips = cardata_store.imported_trip_count(conn, self.vin)
                imported_charges = cardata_store.imported_charge_count(conn, self.vin)
                archive_samples = cardata_store.export_sample_count(conn, self.vin)
                gps_tracks = cardata_store.gps_track_count(conn, self.vin)
        except Exception as err:  # noqa: BLE001 - status must not raise
            # Issue #85: a busy, missing or unreadable store must not look like
            # a genuinely empty history. Keep the zero placeholders for shape,
            # but say so explicitly.
            history, imports_total = [], 0
            imported_trips, imported_charges, archive_samples = 0, 0, 0
            gps_tracks = 0
            history_available = False
            if isinstance(err, cardata_store.StoreUnavailableError):
                history_error = f"unavailable: {err}"
            elif isinstance(err, sqlite3.OperationalError):
                history_error = f"database busy: {err}"
            else:
                history_error = f"{type(err).__name__}: {err}"
        try:
            pending = len(self._pending_files())
        except OSError:
            pending = 0
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "status": self._status,
            "current": self._current,
            "pending": pending,
            "imported_trips": imported_trips,
            "imported_charges": imported_charges,
            "archive_samples": archive_samples,
            "gps": {
                "path": self.gps_db,
                "available": cardata_gps.available(self.gps_db),
                "device": self.gps_device,
                "devices": cardata_gps.devices(self.gps_db) if self.gps_db else [],
                "tracks": gps_tracks,
                "last": self._gps_last,
            },
            "evconduit": {
                "enabled": self.evconduit_enabled,
                "configured": bool(self.evconduit_key),
                "url": cardata_evconduit.normalize_base(self.evconduit_url),
                "last": self._evconduit_last,
            },
            "last_error": self._last_error,
            "history_available": history_available,
            "history_error": history_error,
            "directory": self.directory,
            "history": history,
            "imports": imports_total,
        }

    # internals

    def _pending_files(self) -> list[str]:
        try:
            names = os.listdir(self.directory)
        except OSError:
            return []
        paths = [
            os.path.join(self.directory, name)
            for name in names
            if name.lower().endswith(".zip")
            and os.path.isfile(os.path.join(self.directory, name))
        ]
        # Newest first: the newest rolling export covers the last 30 days, and
        # every older download is then either a subset (skipped) or the next
        # uncovered month.
        paths.sort(
            key=lambda path: export_date(path, self.tz) or date.min, reverse=True
        )
        return paths

    def _run(self) -> None:
        # Existing backfilled trips may predate this deploy (or the GPS file may
        # have arrived later); attach once before watching for new files.
        self.attach_gps()
        next_evconduit = 0.0
        next_scan = 0.0
        while not self._stop.is_set():
            now = time.time()
            if (
                self.evconduit_enabled
                and self.evconduit_key
                and now >= next_evconduit
            ):
                self.pull_evconduit()
                next_evconduit = time.time() + EVCONDUIT_INTERVAL_SECONDS
                now = time.time()
            if self._scan_requested or now >= next_scan:
                self._scan_requested = False
                next_scan = now + SCAN_INTERVAL_SECONDS
                self._queue_next()
            try:
                item = self._queue.get(timeout=5)
            except queue.Empty:
                continue
            if item is None or self._stop.is_set():
                break
            self._process(item)
        # Drain anything already queued before leaving.
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is not None and not self._stop.is_set():
                self._process(item)

    def _queue_next(self) -> None:
        """Queue the newest file that is not an exact repeat of an imported one.

        Issue #71: a filename-derived window (25 archived days in 31) used to
        move a ZIP to `covered` without reading it, so a missing end day or a
        hole in the archive could be skipped forever. Only the SHA-256 of a
        file whose import succeeded before (`import_seen`) is a safe skip;
        every other file is queued, and the import reconciles overlapping rows
        (fuller session wins, a contained prefix does not replace it).
        """
        pending = self._pending_files()
        if not pending:
            return
        try:
            with cardata_store.opened_read(self.store_path) as conn:
                for path in pending:
                    digest = _digest(path)
                    if not cardata_store.import_seen(conn, digest):
                        self._queue.put(path)
                        return
                    _LOGGER.info(
                        "XPENG cardata: %s was already imported, skipping archive",
                        os.path.basename(path),
                    )
                    self._move(path, "covered")
        except Exception:  # noqa: BLE001 - a status problem must not stop the watcher
            _LOGGER.debug("XPENG cardata coverage check failed", exc_info=True)
            if pending:
                self._queue.put(pending[0])

    def _process(self, path: str) -> bool:
        """Import one file; True when it was recorded as a successful import."""
        if not os.path.isfile(path):
            return False
        try:
            size = os.path.getsize(path)
            fresh = time.time() - os.path.getmtime(path) < PARTIAL_FILE_GRACE_SECONDS
        except OSError:
            return False
        if size == 0 or not zipfile.is_zipfile(path):
            if fresh:
                # A Drive copy still arriving. Leave it in place and try again
                # rather than moving a good file to failed/.
                _LOGGER.debug(
                    "XPENG cardata: %s is not a complete zip yet, retrying later",
                    os.path.basename(path),
                )
                # Do not rescan immediately: a Drive copy may take minutes, and
                # a self-scheduled rescan would spin on the same partial file.
                return False
            self._last_error = f"{os.path.basename(path)} is not a readable zip"
            self._move(path, "failed")
            self._scan_requested = True
            return False
        self._status = STATUS_PARSING
        self._current = os.path.basename(path)
        try:
            result = import_zip(
                path, store_path=self.store_path, vin=self.vin, tz=self.tz
            )
            if result.get("error") or result.get("archive_error"):
                self._last_error = result.get("error") or result.get("archive_error")
                if fresh and result.get("error_type") in (
                    "EOFError", "BadZipFile", "LargeZipFile"
                ):
                    # The file changed while it was being read (a sync replace).
                    # Leave it for the next scan; the session rows are committed
                    # and a retry only adds what is missing.
                    self._scan_requested = True
                    return False
                if fresh and result.get("archive_error"):
                    self._scan_requested = True
                    return False
                self._move(path, "failed")
                self._scan_requested = True
                return False
            self._imported += 1
            self._last_error = None
            if result.get("duplicate_of"):
                _LOGGER.info(
                    "XPENG cardata: %s was already imported, skipping",
                    result["filename"],
                )
            self._move(path, "imported")
            self.attach_gps()
            # Coverage changed (or the file was a duplicate): look again.
            self._scan_requested = True
            _LOGGER.info(
                "XPENG cardata import %s: %s trips, %s charges, %s skipped",
                result["filename"], result["trips"], result["charges"], result["skipped"],
            )
            return True
        except Exception as err:  # noqa: BLE001 - the watcher must never die
            self._last_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("XPENG cardata import failed for %s: %s", path, err)
            self._move(path, "failed")
            return False
        finally:
            self._status = STATUS_IDLE
            self._current = None

    def _move(self, path: str, folder: str) -> None:
        target_dir = os.path.join(self.directory, folder)
        try:
            os.makedirs(target_dir, exist_ok=True)
            target = os.path.join(target_dir, os.path.basename(path))
            if os.path.exists(target):
                stamp = datetime.now(tz=self.tz).strftime("%Y%m%d-%H%M%S")
                target = os.path.join(target_dir, f"{stamp}-{os.path.basename(path)}")
            shutil.move(path, target)
        except OSError as err:
            _LOGGER.warning("Could not move imported file %s: %s", path, err)
