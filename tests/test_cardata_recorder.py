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
import sys
import tempfile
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

    def async_add_listener(self, callback):
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def push(self, data, *, age_seconds=0):
        self.data = data
        self.last_data_timestamp = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        for callback in list(self._listeners):
            callback()


def frame(*, soc=60, odometer=12000.0, charging=False, power=0.0):
    return {
        "vin": VIN,
        "msg_content": {
            "instant": {
                "charge": {
                    "battery_soc": soc,
                    "charging_state": 2 if charging else 0,
                },
                "odometer": {"total_mileage": odometer},
            },
            "interval": {"charge": {"power": power}},
        },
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

    async def test_vehicle_identity_is_recorded(self):
        await self.recorder.async_stop()
        with store.opened(self.path) as conn:
            vehicle = store.get_vehicle(conn, VIN)
        self.assertEqual(vehicle["name"], "G6")
        self.assertEqual(vehicle["capacity_kwh"], 87.5)

    async def test_the_writer_flushes_what_is_still_queued(self):
        # No sleeping: the stop path must drain the queue itself.
        for soc in (60, 62, 64):
            self.coordinator.push(frame(soc=soc))
        await self.recorder.async_stop()
        self.assertEqual(len(self._rows()), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
