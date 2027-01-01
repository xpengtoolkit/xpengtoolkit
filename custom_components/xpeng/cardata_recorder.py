"""Persist the telemetry the integration already receives.

The integration is a push consumer: MQTT frames arrive, the coordinator merges
them with the REST fallback, entities update, and the last frame is all that
survives a restart. This module is the durable consumer - one listener on the
coordinator, one writer thread, one SQLite file.

Why a thread and not an executor job
------------------------------------
Every accepted frame is offered here, and a 1 Hz drive would otherwise put a
disk write on Home Assistant's shared executor once a second. Instead the loop
does the cheap part (normalise, throttle, enqueue) and a single daemon thread
owns every write. The queue is bounded: if the disk stalls, frames are dropped
and **counted**, never queued behind an unbounded backlog - the same rule the
CAN capture recorder already follows.

What gets stored
----------------
The throttling rules live in ``cardata_derive.should_store``; the recorder only
supplies the previous row and the last stored timestamp. Derived trips, charges
and day rollups are rebuilt from the samples every few minutes, so a rule change
needs no migration and a late sample repairs the day it belongs to.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from . import cardata_analytics, cardata_derive, cardata_store

_LOGGER = logging.getLogger(__name__)

#: Rows in flight. A day of driving is a few thousand; this is minutes of slack,
#: and the point at which dropping is better than growing without bound.
QUEUE_SIZE = 2000

#: Wakes are rare (a handful a day), so this only has to cover a stalled disk.
WAKE_QUEUE_SIZE = 200

#: A frame whose own timestamp is older than this is not evidence of the car
#: *now*: a restored cache is hours old and must not be written as a new sample.
#: The REST fallback deliberately does not move ``last_data_timestamp``, so the
#: gate is a full day rather than minutes - a parked car's widget poll is still
#: the best reading available, while a cache restored after a week away is not.
MAX_FRAME_AGE_SECONDS = 24 * 3600

#: Derived tables are rebuilt this often, covering this many days back. Three
#: days covers a drive that started before midnight and a charge still running.
DERIVE_INTERVAL_SECONDS = 300
REBUILD_DAYS = 3

#: Samples older than this are pruned. Trips, charges and days stay forever;
#: they are a few hundred kilobytes a year.
DEFAULT_RETENTION_DAYS = 730

#: Minimum seconds between two prune passes.
PRUNE_INTERVAL_SECONDS = 6 * 3600


class CardataRecorder:
    """One vehicle's local recorder."""

    def __init__(
        self,
        *,
        hass,
        vin: str,
        coordinator,
        store_path: str,
        capacity_kwh: float | None,
        timezone_obj: timezone,
        rate: float | None = None,
        currency: str = "AUD",
        retention_days: int = DEFAULT_RETENTION_DAYS,
        name: str | None = None,
        model: str | None = None,
    ) -> None:
        self.hass = hass
        self.vin = vin
        self.coordinator = coordinator
        self.store_path = store_path
        self.capacity_kwh = capacity_kwh
        self.tz = timezone_obj
        self.rate = rate
        self.currency = currency
        self.retention_days = max(30, int(retention_days))
        self.name = name
        self.model = model

        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._remove_listener = None
        self._last_sample: dict[str, Any] | None = None
        self._last_stored_ts: int | None = None
        self._wake_queue: queue.Queue[dict[str, Any]] = queue.Queue(
            maxsize=WAKE_QUEUE_SIZE
        )
        self._last_frame_seq = 0
        self._last_frame_at: float | None = None
        #: When the last full state arrived. The quiet gap is measured from this,
        #: never from a stub-class ack: a sleeping car answers with those, and a
        #: wake begins with one (the ack, then the full state a second later).
        self._last_full_at: float | None = None
        self._pending_last_full: int | None = None
        self._last_wake_ts: int | None = None
        # Issue #77: a failed transaction keeps its bounded batch here and is
        # retried before anything new is dequeued. Only one batch is ever held.
        self._retry_samples: list[dict[str, Any]] = []
        self._retry_wakes: list[dict[str, Any]] = []
        self._wakes_written = 0
        self._dropped = 0
        self._written = 0
        self._lost = 0
        self._last_write: float | None = None
        self._last_error: str | None = None
        self._started_at = int(time.time())

    # ── lifecycle ──────────────────────────────────────────

    async def async_start(self) -> None:
        """Open the store, seed the throttle, subscribe and start writing."""
        await self.hass.async_add_executor_job(self._prepare)
        self._remove_listener = self.coordinator.async_add_listener(
            self._on_coordinator_update
        )
        self._seed_from_coordinator()
        self._thread = threading.Thread(
            target=self._run, name=f"xpeng-cardata-{self.vin}", daemon=True
        )
        self._thread.start()
        _LOGGER.info("XPENG cardata recorder started for %s", self.vin)

    async def async_stop(self) -> None:
        if self._remove_listener is not None:
            try:
                self._remove_listener()
            except Exception:  # noqa: BLE001 - unload must not raise
                _LOGGER.debug("could not unsubscribe cardata listener", exc_info=True)
            self._remove_listener = None
        self._stop.set()
        if self._thread is not None:
            await self.hass.async_add_executor_job(self._thread.join, 10.0)
            self._thread = None
        _LOGGER.info(
            "XPENG cardata recorder stopped for %s (%s rows written)",
            self.vin, self._written,
        )

    def _seed_from_coordinator(self) -> None:
        """Continue the quiet gap from the frame the setup already accepted.

        The cold-start force-upload lands seconds before this recorder exists
        (measured 2026-12-13: full state 11:59:23, recorder started 11:59:34),
        so without this the first manual wake after a restart has no previous
        full state and is silently not a wake.
        """
        frame_at = getattr(self.coordinator, "last_frame_at", None)
        if frame_at is not None:
            self._last_frame_at = float(frame_at)
            self._last_frame_seq = int(
                getattr(self.coordinator, "frame_seq", 0) or 0
            )
        # last_full_at, not the last frame: a partial arrives between full states
        # every few minutes and would otherwise throw the baseline away.
        full_at = getattr(self.coordinator, "last_full_at", None)
        if full_at is not None:
            self._last_full_at = float(full_at)
            # Persist it too: this boot's cold-start frame arrived before the
            # recorder existed, so the store has no marker for it yet.
            self._pending_last_full = int(full_at)

    def _prepare(self) -> None:
        """Open the file and restore the throttle state from the last row."""
        with cardata_store.opened(self.store_path) as conn:
            cardata_store.upsert_vehicle(
                conn, self.vin, name=self.name, model=self.model,
                capacity_kwh=self.capacity_kwh, updated_at=int(time.time()),
            )
            last = cardata_store.last_sample(conn, self.vin)
            last_wake = cardata_store.last_wake(conn, self.vin)
            stored_full = cardata_store.get_meta(conn, "last_full_state_ts")
        if last is not None:
            self._last_sample = last
            self._last_stored_ts = int(last["ts"])
        # Keeps a restart from counting the same wake twice.
        self._last_wake_ts = last_wake
        # ...and keeps a restart from losing the quiet gap. Without this the
        # first wake after a restart was seeded, not counted (measured
        # 2026-12-14 08:31: the whole overnight park had no baseline).
        try:
            self._last_full_at = float(stored_full) if stored_full else None
        except (TypeError, ValueError):
            self._last_full_at = None
        # A wake is measured against the previous full state, and a restart has
        # none of its own. Counting frames from now means the first frame after a
        # reload cannot be mistaken for one; the full-state baseline itself comes
        # from the store above, so a restart does not lose the quiet gap.
        self._last_frame_at = time.time()

    # ── the hot path ───────────────────────────────────────

    def _on_coordinator_update(self) -> None:
        """Offer one accepted frame. Runs on the event loop: keep it cheap."""
        data = self.coordinator.data
        if not isinstance(data, Mapping):
            return
        stamp = getattr(self.coordinator, "last_data_timestamp", None)
        now = time.time()
        # Issue #54: a REST-fallback merge is a fresh cloud reading, but it
        # deliberately does not touch ``last_data_timestamp`` (the silence
        # watchdog owns that clock). After 24 h of a silent push stream every
        # merged widget frame was therefore treated as a restored cache and the
        # panel stopped updating while the entities kept following the widget.
        # The merge stamps its own time, which only the recorder reads.
        fresh = []
        if stamp is not None:
            try:
                fresh.append(stamp.timestamp())
            except (AttributeError, ValueError, OSError):
                pass
        rest_merge = getattr(self.coordinator, "last_rest_merge_at", None)
        if rest_merge:
            try:
                fresh.append(float(rest_merge))
            except (TypeError, ValueError):
                pass
        if not fresh:
            return
        if now - max(fresh) > MAX_FRAME_AGE_SECONDS:
            # Restored cache or a stale widget: not evidence of the car now.
            return
        # A new car frame bumps frame_seq; a REST widget merge and any other
        # REST notification re-sends the held state without one. The difference
        # matters because the merged state still carries the last pushed drive
        # block: recorded as fresh, a stale "D"/speed turned a parked evening
        # into one long drive and merged two trips (issue #54, 2026-12-20).
        frame_at = getattr(self.coordinator, "last_frame_at", None)
        frame_seq = int(getattr(self.coordinator, "frame_seq", 0) or 0)
        fresh_frame = frame_at is not None and frame_seq != self._last_frame_seq
        # A partial without its own drive block has nothing to say about speed
        # or gear either - the coordinator carries the flag from the frame.
        drive_fresh = fresh_frame and bool(
            getattr(self.coordinator, "last_frame_has_drive_data", True)
        )
        source = "mqtt" if fresh_frame else "rest"
        # One row per second: two activity transitions inside the same second
        # (plug in, start charging) are both real, and the table's key would
        # otherwise silently keep only the first.
        ts = int(now)
        if self._last_stored_ts is not None and ts <= self._last_stored_ts:
            ts = self._last_stored_ts + 1
        sample = cardata_derive.normalize_sample(
            data, vin=self.vin, ts=ts, source=source, drive_fresh=drive_fresh
        )
        if sample is None:
            return
        # Before the throttle: a wake is a frame, not a row, and the frames that
        # matter are exactly the ones the 15-minute parked cadence would skip.
        self._note_frame(sample)
        if not cardata_derive.should_store(
            self._last_sample, sample, self._last_stored_ts
        ):
            return
        self._last_sample = sample
        self._last_stored_ts = sample["ts"]
        try:
            self._queue.put_nowait(sample)
        except queue.Full:
            self._dropped += 1

    def _note_frame(self, sample: Mapping[str, Any]) -> None:
        """Turn a full-state frame after a quiet gap into a wake row.

        The rules live in ``cardata_derive.wake_row``; this only supplies the
        frame's own facts (kind, size, mode) and the poll that was sent last, so
        a wake this integration asked for can be told from one the car did on
        its own.
        """
        coordinator = self.coordinator
        frame_at = getattr(coordinator, "last_frame_at", None)
        seq = int(getattr(coordinator, "frame_seq", 0) or 0)
        if frame_at is None or seq == self._last_frame_seq:
            return
        previous = self._last_full_at
        self._last_frame_seq = seq
        self._last_frame_at = float(frame_at)
        kind = getattr(coordinator, "last_frame_kind", None)
        if kind == "full":
            self._last_full_at = float(frame_at)
            self._pending_last_full = int(frame_at)
        if previous is None:
            if kind == "full" and cardata_derive.is_parked_sample(sample):
                _LOGGER.info(
                    "Wake check: first full state since start — seeds the quiet "
                    "gap at %s",
                    datetime.fromtimestamp(float(frame_at), self.tz).isoformat(
                        timespec="seconds"
                    ),
                )
            return
        status = getattr(coordinator, "poll_status", None) or {}
        query_at = status.get("last_query_at")
        row = cardata_derive.wake_row(
            previous,
            int(frame_at),
            sample,
            kind=kind,
            frame_bytes=getattr(coordinator, "last_frame_bytes", None),
            mode=getattr(coordinator, "last_frame_mode", None),
            query_kind=status.get("last_query_kind"),
            query_at=int(query_at) if query_at else None,
            since_stub=getattr(coordinator, "last_frame_since_stub", None),
            previous_wake_ts=self._last_wake_ts,
        )
        if row is None:
            # A full state while parked that did not count is worth a line: it
            # is either a burst (cooldown) or a wake the rule was too strict for.
            if kind == "full" and cardata_derive.is_parked_sample(sample):
                stub_age = getattr(coordinator, "last_frame_since_stub", None)
                _LOGGER.info(
                    "Wake check: full state after %.0fs (stub %s) — not a wake",
                    float(frame_at) - float(previous),
                    f"{stub_age:.0f}s ago" if stub_age is not None else "none",
                )
            return
        self._last_wake_ts = row["ts"]
        _LOGGER.info(
            "Parked wake recorded at %s: %s, gap %.0fs, source %s",
            datetime.fromtimestamp(row["ts"], self.tz).isoformat(timespec="seconds"),
            row["kind"], row["gap_s"], row["source"],
        )
        try:
            self._wake_queue.put_nowait(row)
        except queue.Full:
            self._dropped += 1

    # ── the writer thread ──────────────────────────────────

    def _collect_batch(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The next bounded batch; a failed previous one is retried first."""
        if self._retry_samples or self._retry_wakes:
            return list(self._retry_samples), list(self._retry_wakes)
        batch: list[dict[str, Any]] = []
        wakes: list[dict[str, Any]] = []
        try:
            batch.append(self._queue.get(timeout=1.0))
        except queue.Empty:
            pass
        while len(batch) < 200:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        while len(wakes) < 200:
            try:
                wakes.append(self._wake_queue.get_nowait())
            except queue.Empty:
                break
        return batch, wakes

    def _write_batch(
        self, batch: list[dict[str, Any]], wakes: list[dict[str, Any]]
    ) -> None:
        """Commit one batch; counters and markers advance only after commit.

        On any failure the batch is retained for the next attempt (issue #77).
        ``INSERT OR IGNORE``'s stable primary keys make a retry after an
        ambiguous commit harmless.
        """
        pending_full = self._pending_last_full
        if not batch and not wakes and pending_full is None:
            return
        try:
            with cardata_store.opened(self.store_path) as conn:
                written = cardata_store.insert_samples(conn, batch) if batch else 0
                wakes_written = cardata_store.insert_wakes(conn, wakes)
                if pending_full is not None:
                    cardata_store.set_meta(
                        conn, "last_full_state_ts", str(pending_full)
                    )
            # The with-block above has committed by the time we get here.
            self._written += written
            self._wakes_written += wakes_written
            if pending_full is not None and self._pending_last_full == pending_full:
                self._pending_last_full = None
            self._retry_samples.clear()
            self._retry_wakes.clear()
            self._last_write = time.time()
        except Exception:
            if batch or wakes:
                self._retry_samples = list(batch)
                self._retry_wakes = list(wakes)
            raise

    def _run(self) -> None:
        next_derive = 0.0
        next_prune = time.time() + PRUNE_INTERVAL_SECONDS
        while not self._stop.is_set():
            try:
                batch, wakes = self._collect_batch()
                now = time.time()
                self._write_batch(batch, wakes)
                if now >= next_derive:
                    self._rebuild(now)
                    next_derive = now + DERIVE_INTERVAL_SECONDS
                if now >= next_prune:
                    self._prune(now)
                    next_prune = now + PRUNE_INTERVAL_SECONDS
                # Only a loop that got here (including a successful retry)
                # clears the failure evidence.
                self._last_error = None
            except Exception as err:  # noqa: BLE001 - the recorder must never die
                self._last_error = f"{type(err).__name__}: {err}"
                _LOGGER.warning("XPENG cardata write failed: %s", err, exc_info=True)
                time.sleep(5)
        self._drain()

    def _drain(self) -> None:
        """Write what is still queued when the recorder is stopped."""
        rows: list[dict[str, Any]] = list(self._retry_samples)
        wakes: list[dict[str, Any]] = list(self._retry_wakes)
        while True:
            try:
                rows.append(self._queue.get_nowait())
            except queue.Empty:
                break
        while True:
            try:
                wakes.append(self._wake_queue.get_nowait())
            except queue.Empty:
                break
        if not rows and not wakes and self._pending_last_full is None:
            return
        try:
            self._write_batch(rows, wakes)
        except Exception as err:  # noqa: BLE001
            # There is no next iteration at shutdown: count what is now
            # permanently lost and keep the error visible in the stats.
            self._lost += len(rows) + len(wakes)
            self._retry_samples.clear()
            self._retry_wakes.clear()
            self._last_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning(
                "XPENG cardata final flush failed (%s samples, %s wakes lost): %s",
                len(rows), len(wakes), err,
            )

    def _rebuild(self, now: float) -> None:
        """Re-derive the last few days from their samples, idempotently."""
        end = int(now)
        start = int((datetime.fromtimestamp(now, self.tz) - timedelta(days=REBUILD_DAYS)).timestamp())
        with cardata_store.opened(self.store_path) as conn:
            # Issue #54: a trip that started before the window but ends inside
            # it used to be re-derived from a truncated sample set every time
            # the window's start moved (every 5 minutes), each copy inserted
            # while the full row survived - overlapping trips, ~45 for one day.
            # Start the rebuild at the earliest row the window touches, and at
            # any overlapping pair, so one pass replaces the whole cluster.
            start = cardata_store.rebuild_start(conn, self.vin, start, end)
            samples = cardata_store.samples_between(conn, self.vin, start, end)
            if not samples:
                return
            # Never delete rows older than the first sample we hold: they
            # cannot be re-derived, so they must keep standing.
            if int(samples[0]["ts"]) > start:
                start = int(samples[0]["ts"])
            trips, tracks = cardata_derive.segment_trips(
                samples, capacity_kwh=self.capacity_kwh
            )
            charges, curves = cardata_derive.segment_charges(
                samples, capacity_kwh=self.capacity_kwh
            )
            # A measured export charge is canonical. Do not recreate the live
            # estimate for a session the export already describes.
            exported = cardata_store.export_charges_overlapping(
                conn, self.vin, start, end
            )
            if exported:
                charges = [
                    charge
                    for charge in charges
                    if not cardata_store.charge_superseded_by_export(charge, exported)
                ]
                curves = {
                    key: value for key, value in curves.items()
                    if key in {charge["id"] for charge in charges}
                }
            cardata_store.replace_trips(conn, self.vin, start, end, trips, tracks)
            cardata_store.replace_charges(conn, self.vin, start, end, charges, curves)

            first_day = cardata_derive.local_day(start, self.tz)
            last_day = cardata_derive.local_day(end, self.tz)
            first_epoch, _ = cardata_analytics.epoch_bounds(first_day, last_day, self.tz)
            _, last_epoch = cardata_analytics.epoch_bounds(first_day, last_day, self.tz)
            all_trips = cardata_store.trips_between(conn, self.vin, first_epoch, last_epoch)
            all_charges = cardata_store.charges_between(conn, self.vin, first_epoch, last_epoch)
            rows = cardata_derive.daily_rows(
                all_trips, all_charges, vin=self.vin, tz=self.tz
            )
            cardata_store.replace_daily(conn, self.vin, first_day, last_day, rows)

    def _prune(self, now: float) -> None:
        cutoff = int(now) - self.retention_days * 86400
        with cardata_store.opened(self.store_path) as conn:
            removed = cardata_store.delete_samples_before(conn, self.vin, cutoff)
            cardata_store.delete_wakes_before(conn, self.vin, cutoff)
            archived = cardata_store.delete_export_samples_before(conn, self.vin, cutoff)
        if removed or archived:
            _LOGGER.info(
                "XPENG cardata pruned %s samples and %s archive rows older than %s days",
                removed, archived, self.retention_days,
            )

    # ── reporting ──────────────────────────────────────────

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "running": bool(self._thread and self._thread.is_alive()),
            "started_at": self._started_at,
            "written": self._written,
            "wakes": self._wakes_written,
            "dropped": self._dropped,
            "lost": self._lost,
            "pending_retry": len(self._retry_samples) + len(self._retry_wakes),
            "last_write": self._last_write,
            "last_error": self._last_error,
            "queued": self._queue.qsize(),
        }
