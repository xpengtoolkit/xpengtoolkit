#!/usr/bin/env python3
"""The recorder end to end: coordinator frame -> queued -> SQLite row.

    python3 tests/test_cardata_recorder.py

No Home Assistant: the recorder only expects an object that runs executor jobs
and a coordinator that exposes ``data``/``last_data_timestamp`` and hands back a
listener. That is exactly the seam this test stands on, so the wiring - not the
SQL - is what is under test.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()
VIN = "L1NNSGHA0SB000000"


def _package() -> types.ModuleType:
    package = types.ModuleType("xpengtest")
    package.__path__ = []  # type: ignore[attr-defined]
    sys.modules["xpengtest"] = package
    for name in ("cardata_store", "cardata_derive", "cardata_analytics"):
        spec = importlib.util.spec_from_file_location(
            f"xpengtest.{name}", PKG / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"xpengtest.{name}"] = module
        spec.loader.exec_module(module)
        setattr(package, name, module)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_recorder", PKG / "cardata_recorder.py"
    )
    recorder_module = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_recorder"] = recorder_module
    spec.loader.exec_module(recorder_module)
    setattr(package, "cardata_recorder", recorder_module)
    return package


package = _package()
store = package.cardata_store
recorder_module = package.cardata_recorder


class FakeHass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class FakeCoordinator:
    def __init__(self):
        self.data = {}
        self.last_data_timestamp = None
        self._listeners = []
        # Frame facts, as the real coordinator stamps them in set_vehicle_data.
        # ``kind=None`` means the push is a notification without a new frame
        # (the REST fallback merge), which is what the other tests exercise.
        self.frame_seq = 0
        self.last_frame_at = None
        self.last_frame_kind = None
        self.last_frame_bytes = None
        self.last_frame_mode = None
        self.last_frame_since_stub = None
        self.last_full_at = None
        self.poll_status = {}
        # Set by the coordinator when a REST-fallback widget merge is adopted.
        self.last_rest_merge_at = 0.0

    def async_add_listener(self, callback):
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def push(self, data, *, age_seconds=0, kind=None, at=None, frame_bytes=None,
             mode=None, poll_status=None, since_stub=None):
        self.data = data
        self.last_data_timestamp = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        if kind is not None:
            self.frame_seq += 1
            self.last_frame_at = time.time() if at is None else float(at)
            self.last_frame_kind = kind
            self.last_frame_bytes = frame_bytes
            self.last_frame_mode = mode
            self.last_frame_since_stub = since_stub
        if poll_status is not None:
            self.poll_status = dict(poll_status)
        for callback in list(self._listeners):
            callback()


def frame(*, soc=60, odometer=12000.0, charging=False, power=0.0,
          shift=None, speed=None):
    instant = {
        "charge": {
            "battery_soc": soc,
            "charging_state": 2 if charging else 0,
        },
        "odometer": {"total_mileage": odometer},
    }
    if shift is not None:
        instant["drive"] = {"shift_state": shift}
    interval = {"charge": {"power": power}}
    if speed is not None:
        interval["drive"] = {"speed": speed}
    return {
        "vin": VIN,
        "msg_content": {"instant": instant, "interval": interval},
    }


class RecorderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = f"{self.tmp.name}/cardata.db"
        self.coordinator = FakeCoordinator()
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(),
            vin=VIN,
            coordinator=self.coordinator,
            store_path=self.path,
            capacity_kwh=87.5,
            timezone_obj=timezone.utc,
            rate=0.30,
            currency="AUD",
            name="G6",
        )
        await self.recorder.async_start()

    async def asyncTearDown(self):
        await self.recorder.async_stop()
        self.tmp.cleanup()

    def _rows(self):
        with store.opened(self.path) as conn:
            return store.samples_between(conn, VIN, 0, 2**40)

    async def test_each_activity_change_is_stored(self):
        self.coordinator.push(frame(soc=60))
        self.coordinator.push(frame(soc=60, charging=True, power=7.0))
        self.coordinator.push(frame(soc=61, charging=False))
        await self.recorder.async_stop()
        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["charging"] for row in rows], [0, 1, 0])

    async def test_repeated_frames_of_one_state_are_throttled(self):
        self.coordinator.push(frame(soc=60))
        self.coordinator.push(frame(soc=60))
        self.coordinator.push(frame(soc=60))
        await self.recorder.async_stop()
        self.assertEqual(len(self._rows()), 1)

    async def test_a_stale_frame_is_not_written(self):
        self.coordinator.push(frame(soc=70), age_seconds=2 * 24 * 3600)
        await self.recorder.async_stop()
        self.assertEqual(self._rows(), [])

    async def test_a_rest_merge_does_not_carry_the_stale_gear_forward(self):
        """Issue #54: the widget merge inherited the last pushed D/speed."""
        self.coordinator.push(
            frame(odometer=12000.0, shift=1, speed=40.0), kind="full"
        )
        # A REST widget merge: a new odometer reading, no new car frame.
        self.coordinator.push(
            frame(odometer=12002.0, shift=1, speed=40.0)
        )
        await self.recorder.async_stop()
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["shift"], "D")
        self.assertIsNone(rows[1]["shift"])
        self.assertIsNone(rows[1]["speed_kmh"])
        self.assertEqual(rows[1]["odometer_km"], 12002.0)
        self.assertEqual(rows[1]["source"], "rest")

    async def test_a_partial_without_a_drive_block_does_not_claim_the_old_gear(self):
        self.coordinator.push(
            frame(odometer=12000.0, shift=1, speed=40.0), kind="full"
        )
        self.coordinator.last_frame_has_drive_data = False
        self.coordinator.push(
            frame(odometer=12002.0, shift=1, speed=40.0), kind="partial"
        )
        await self.recorder.async_stop()
        rows = self._rows()
        self.assertEqual(rows[0]["shift"], "D")
        self.assertIsNone(rows[1]["shift"])
        self.assertIsNone(rows[1]["speed_kmh"])

    async def test_a_partial_with_its_own_drive_block_still_reports_the_gear(self):
        self.coordinator.push(
            frame(odometer=12000.0, shift=1, speed=40.0), kind="full"
        )
        self.coordinator.last_frame_has_drive_data = True
        self.coordinator.push(
            frame(odometer=12002.0, shift=1, speed=45.0), kind="partial"
        )
        await self.recorder.async_stop()
        rows = self._rows()
        self.assertEqual(rows[1]["shift"], "D")
        self.assertEqual(rows[1]["speed_kmh"], 45.0)

    async def test_a_rest_merge_after_a_day_of_silence_is_recorded(self):
        """Issue #54: the widget merge is fresh though MQTT has been quiet 2 days.

        ``last_data_timestamp`` stays MQTT-only on purpose (the silence watchdog
        reads it), so the recorder used to treat every merged widget frame as a
        restored cache once the fan-out had been silent for 24 h - and the panel
        stopped updating while the entities kept following the widget.
        """
        self.coordinator.push(frame(soc=70), age_seconds=2 * 24 * 3600)
        self.coordinator.last_rest_merge_at = time.time()
        self.coordinator.push(
            frame(soc=71, odometer=12004.0), age_seconds=2 * 24 * 3600
        )
        await self.recorder.async_stop()
        rows = self._rows()
        self.assertEqual([row["soc"] for row in rows], [71.0])

    async def test_an_old_rest_merge_is_not_recorded(self):
        self.coordinator.push(frame(soc=70), age_seconds=3 * 24 * 3600)
        self.coordinator.last_rest_merge_at = time.time() - 2 * 24 * 3600
        self.coordinator.push(frame(soc=71), age_seconds=3 * 24 * 3600)
        await self.recorder.async_stop()
        self.assertEqual(self._rows(), [])

    async def test_vehicle_identity_is_recorded(self):
        await self.recorder.async_stop()
        with store.opened(self.path) as conn:
            vehicle = store.get_vehicle(conn, VIN)
        self.assertEqual(vehicle["name"], "G6")
        self.assertEqual(vehicle["capacity_kwh"], 87.5)

    def _wakes(self):
        with store.opened(self.path) as conn:
            return store.wakes_between(conn, VIN, 0, 2**40)

    async def test_a_full_state_after_a_quiet_gap_is_a_wake(self):
        base = time.time()
        # The first full state after a start seeds the gap; it is not a wake.
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        self.coordinator.push(frame(soc=59), kind="full", at=base + 3600,
                               frame_bytes=4909, mode=1)
        await self.recorder.async_stop()
        wakes = self._wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["source"], "car")
        self.assertEqual(wakes[0]["gap_s"], 3600)
        self.assertEqual(wakes[0]["bytes"], 4909)

    async def test_a_force_upload_just_before_the_wake_is_credited(self):
        base = time.time()
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        self.coordinator.push(
            frame(soc=59), kind="full", at=base + 3600,
            poll_status={"last_query_kind": "force_upload",
                         "last_query_at": int(base + 3600 - 30)},
        )
        await self.recorder.async_stop()
        self.assertEqual(self._wakes()[0]["source"], "integration")

    async def test_a_stub_before_the_full_state_makes_a_short_gap_a_wake(self):
        base = time.time()
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        self.coordinator.push(frame(soc=59), kind="full", at=base + 120,
                               since_stub=30)
        await self.recorder.async_stop()
        wakes = self._wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["gap_s"], 120)

    async def test_the_wake_ack_does_not_hide_the_wake_it_precedes(self):
        # Measured 2026-12-13: the car answers the wake command with a short ack
        # (a 283 B partial) and the full state a second later. The gap is the
        # time since the last *full* state, so that ack cannot reset it to 1 s.
        base = time.time()
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        self.coordinator.push(frame(soc=60), kind="partial", at=base + 1200)
        self.coordinator.push(frame(soc=59), kind="full", at=base + 1201)
        await self.recorder.async_stop()
        wakes = self._wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["gap_s"], 1201)

    async def test_a_burst_of_full_states_is_one_wake(self):
        base = time.time()
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        self.coordinator.push(frame(soc=59), kind="full", at=base + 3600)
        self.coordinator.push(frame(soc=59), kind="full", at=base + 3810,
                               since_stub=60)
        await self.recorder.async_stop()
        self.assertEqual(len(self._wakes()), 1)

    async def test_a_restart_continues_the_gap_from_the_setup_frame(self):
        # Measured 2026-12-13: the cold-start full state lands before the
        # recorder starts, so the first manual wake after a restart had no
        # previous full state and was silently dropped.
        base = time.time() - 7200
        self.coordinator.frame_seq = 1
        self.coordinator.last_frame_at = base
        self.coordinator.last_frame_kind = "full"
        self.coordinator.last_full_at = base
        await self.recorder.async_stop()
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(), vin=VIN, coordinator=self.coordinator,
            store_path=self.path, capacity_kwh=87.5, timezone_obj=timezone.utc,
            rate=0.30, currency="AUD", name="G6",
        )
        await self.recorder.async_start()
        self.coordinator.push(frame(soc=59), kind="full", at=base + 1200)
        await self.recorder.async_stop()
        wakes = self._wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["gap_s"], 1200)

    async def test_a_partial_as_the_last_frame_does_not_hide_the_baseline(self):
        # 2026-12-14 08:31: a partial was the last frame at start, so seeding
        # from last_frame_kind threw the full-state baseline away and the first
        # wake after it was seeded instead of counted.
        base = time.time() - 7200
        self.coordinator.frame_seq = 2
        self.coordinator.last_frame_at = base + 600
        self.coordinator.last_frame_kind = "partial"
        self.coordinator.last_full_at = base
        await self.recorder.async_stop()
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(), vin=VIN, coordinator=self.coordinator,
            store_path=self.path, capacity_kwh=87.5, timezone_obj=timezone.utc,
            rate=0.30, currency="AUD", name="G6",
        )
        await self.recorder.async_start()
        self.coordinator.push(frame(soc=59), kind="full", at=base + 1200)
        await self.recorder.async_stop()
        wakes = self._wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["gap_s"], 1200)

    async def test_the_baseline_survives_a_restart(self):
        base = time.time() - 7200
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        await self.recorder.async_stop()
        with store.opened(self.path) as conn:
            self.assertEqual(
                store.get_meta(conn, "last_full_state_ts"), str(int(base))
            )
        fresh = FakeCoordinator()
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(), vin=VIN, coordinator=fresh,
            store_path=self.path, capacity_kwh=87.5, timezone_obj=timezone.utc,
            rate=0.30, currency="AUD", name="G6",
        )
        await self.recorder.async_start()
        fresh.push(frame(soc=59), kind="full", at=base + 3600)
        await self.recorder.async_stop()
        wakes = self._wakes()
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["gap_s"], 3600)

    async def test_an_awake_car_that_keeps_talking_is_not_a_wake(self):
        base = time.time()
        self.coordinator.push(frame(soc=60), kind="full", at=base)
        self.coordinator.push(frame(soc=59), kind="full", at=base + 120)
        await self.recorder.async_stop()
        self.assertEqual(self._wakes(), [])

    async def test_the_writer_flushes_what_is_still_queued(self):
        # No sleeping: the stop path must drain the queue itself.
        for soc in (60, 62, 64):
            self.coordinator.push(frame(soc=soc))
        await self.recorder.async_stop()
        self.assertEqual(len(self._rows()), 3)


T0 = 1_700_000_000


class RebuildBoundaryTest(unittest.TestCase):
    """Issue #54: the sliding 3-day rebuild window must not mint duplicates.

    The recorder re-derives trips and charges from ``now - REBUILD_DAYS`` every
    five minutes. Replacing only rows whose *start* is inside the window meant
    that once the window's start slid into a drive, every rebuild derived a
    shorter trip that started later and ended at the same point, inserted it,
    and left the full row (its start now before the window) in place: ~45
    overlapping trips for one 15 Dec drive, and the 30-day distance inflated
    roughly ten times.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = f"{self.tmp.name}/cardata.db"
        self.coordinator = FakeCoordinator()
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(),
            vin=VIN,
            coordinator=self.coordinator,
            store_path=self.path,
            capacity_kwh=87.5,
            timezone_obj=timezone.utc,
            rate=0.30,
            currency="AUD",
            name="G6",
        )

    def _insert(self, rows):
        with store.opened(self.path) as conn:
            store.insert_samples(conn, rows)

    def _trips(self):
        with store.opened(self.path) as conn:
            return store.trips_between(conn, VIN, 0, 2**40)

    def _charges(self):
        with store.opened(self.path) as conn:
            return store.charges_between(conn, VIN, 0, 2**40)

    @staticmethod
    def _polled(ts, odo, soc=70.0):
        return {
            "vin": VIN, "ts": ts, "soc": soc, "range_km": None,
            "odometer_km": odo, "speed_kmh": 0.0, "power_kw": 0.0,
            "lat": None, "lon": None, "heading": None, "charging": 0,
            "plugged": 0, "shift": "P", "source": "rest",
        }

    def _drive(self):
        """Ten REST-polled samples, 5 minutes apart, 2 km each - a 18 km drive."""
        return [
            self._polled(T0 + i * 300, 14784.0 + i * 2.0, 73.0 - i)
            for i in range(10)
        ]

    def test_the_sliding_window_does_not_mint_duplicate_trips(self):
        self._insert(self._drive())
        # First while the window still starts before the drive: the full trip.
        self.recorder._rebuild(T0 + 3 * 86400 - 3600)
        self.assertEqual([t["started_at"] for t in self._trips()], [T0])
        # Now the 3-day window's start has slid into the drive, twice, as it
        # does every five minutes.
        self.recorder._rebuild(T0 + 3 * 86400 + 1200)
        self.recorder._rebuild(T0 + 3 * 86400 + 1500)
        trips = self._trips()
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], T0)
        self.assertEqual(trips[0]["distance_km"], 18.0)

    def test_a_rebuilt_charge_is_not_duplicated_either(self):
        start = T0 + 40_000
        rows = [
            dict(
                self._polled(start + i * 60, 14800.0, 40.0 + i * 2.0),
                charging=1, plugged=1, power_kw=7.0,
            )
            for i in range(11)
        ]
        self._insert(rows)
        self.recorder._rebuild(start + 3 * 86400 - 3600)
        self.assertEqual([c["started_at"] for c in self._charges()], [start])
        self.recorder._rebuild(start + 3 * 86400 + 300)
        self.recorder._rebuild(start + 3 * 86400 + 600)
        charges = self._charges()
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["started_at"], start)

    def test_a_store_damaged_by_the_old_window_heals(self):
        samples = self._drive()
        self._insert(samples)
        derive = package.cardata_derive
        full, _ = derive.segment_trips(samples)
        partial, _ = derive.segment_trips(samples[4:])
        self.assertEqual(len(full), 1)
        self.assertEqual(len(partial), 1)
        # What the old sliding window left behind: the full trip and a copy
        # that starts later and overlaps it.
        with store.opened(self.path) as conn:
            store.replace_trips(conn, VIN, 0, 2**40, full + partial, {})
        self.assertEqual(len(self._trips()), 2)
        # A rebuild a day later, when a 3-day window no longer touches the
        # drive: the overlap itself pulls the pair into the rebuild.
        self.recorder._rebuild(T0 + 5 * 86400)
        trips = self._trips()
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["started_at"], T0)
        self.assertEqual(trips[0]["distance_km"], 18.0)


class WriteRetentionTest(unittest.TestCase):
    """Issue #77: a failed commit keeps its batch and accounts for loss."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = f"{self.tmp.name}/cardata.db"
        with store.opened(self.path):
            pass
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(), vin=VIN, coordinator=FakeCoordinator(),
            store_path=self.path, capacity_kwh=87.5, timezone_obj=timezone.utc,
            rate=0.30, currency="AUD", name="G6",
        )

    def _row(self, ts=T0):
        return {"vin": VIN, "ts": ts, "soc": 60, "source": "mqtt"}

    def _wake(self, ts=T0):
        return {"vin": VIN, "ts": ts, "kind": "full"}

    def test_a_failed_batch_is_retained_and_the_marker_waits_for_commit(self):
        original = store.insert_samples
        calls = {"n": 0}

        def flaky(conn, rows):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("synthetic write error")
            return original(conn, rows)

        self.recorder._pending_last_full = 1234
        store.insert_samples = flaky
        try:
            with self.assertRaises(sqlite3.OperationalError):
                self.recorder._write_batch([self._row()], [self._wake()])
            self.assertEqual(len(self.recorder._retry_samples), 1)
            self.assertEqual(len(self.recorder._retry_wakes), 1)
            self.assertEqual(self.recorder._written, 0)
            with store.opened_read(self.path) as conn:
                self.assertIsNone(store.get_meta(conn, "last_full_state_ts"))
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 0
                )
            batch, wakes = self.recorder._collect_batch()
            self.recorder._write_batch(batch, wakes)
        finally:
            store.insert_samples = original
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.recorder._retry_samples, [])
        self.assertEqual(self.recorder._retry_wakes, [])
        self.assertEqual(self.recorder._written, 1)
        self.assertEqual(self.recorder._wakes_written, 1)
        self.assertEqual(self.recorder._lost, 0)
        with store.opened_read(self.path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM wakes").fetchone()[0], 1
            )
            self.assertEqual(
                store.get_meta(conn, "last_full_state_ts"), "1234"
            )

    def test_the_run_loop_retries_the_same_rows_and_recovers(self):
        original_insert = store.insert_samples
        calls = {"n": 0}

        def flaky(conn, rows):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("synthetic write error")
            return original_insert(conn, rows)

        real_time = recorder_module.time
        recorder_module.time = types.SimpleNamespace(
            time=time.time, sleep=lambda _seconds: None
        )
        store.insert_samples = flaky
        self.recorder._queue.put(self._row())
        self.recorder._wake_queue.put(self._wake())
        thread = threading.Thread(target=self.recorder._run, daemon=True)
        try:
            thread.start()
            deadline = time.time() + 5
            while time.time() < deadline and self.recorder._written < 1:
                time.sleep(0.01)
            self.recorder._stop.set()
            thread.join(3)
        finally:
            self.recorder._stop.set()
            recorder_module.time = real_time
            store.insert_samples = original_insert
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(self.recorder._written, 1)
        self.assertEqual(self.recorder._lost, 0)
        self.assertIsNone(self.recorder._last_error)
        with store.opened_read(self.path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM wakes").fetchone()[0], 1
            )

    def test_the_final_drain_counts_what_it_cannot_write(self):
        original = store.insert_samples
        store.insert_samples = lambda conn, rows: (_ for _ in ()).throw(
            sqlite3.OperationalError("synthetic final write error")
        )
        try:
            self.recorder._queue.put(self._row())
            self.recorder._drain()
        finally:
            store.insert_samples = original
        self.assertEqual(self.recorder._lost, 1)
        self.assertIn("synthetic final write error", self.recorder._last_error)
        self.assertEqual(self.recorder._retry_samples, [])
        self.assertEqual(self.recorder._retry_wakes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
