#!/usr/bin/env python3
"""A car that does not answer is not asked to wake every minute for ever.

A parked, unplugged car can report ``interval.charge.power`` with no cable in,
which read as charging, so the periodic query force-uploaded every minute. The
same state restored from the cache at startup kept that going for a car that
no longer answered at all.

    python3 tests/test_unanswered_wake.py
"""
from __future__ import annotations

import ast
import importlib.util
import logging
import pathlib
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"{name}_under_test", _component.module_path(f"{name}.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


energy_guard = _load("energy_guard")
poll_status = _load("poll_status")

INIT_TREE = ast.parse(_component.module_path("__init__.py").read_text(encoding="utf-8"))


def _state(power, **charge):
    return {
        "msg_content": {
            "instant": {"charge": charge},
            "interval": {"charge": {"power": power, "voltage": 0}},
        }
    }


#: The charge section of a powered, unplugged, parked car.
UNPLUGGED = {
    "charging_state": 15,
    "charge_gun_status": 0,
    "charge_connector_status": 7,
    "slow_charge_port_status": 2,
}


class PowerWithoutACableIsNotACharge(unittest.TestCase):
    def test_an_unplugged_car_is_not_charging(self):
        self.assertFalse(energy_guard.state_is_charging(_state(1600, **UNPLUGGED)))

    def test_power_with_a_cable_in_still_counts(self):
        """EVCC and friends: the session is awake, so the gun reads a cable."""
        plugged = dict(UNPLUGGED, charge_gun_status=4, charging_state=1)
        self.assertTrue(energy_guard.state_is_charging(_state(7200, **plugged)))

    def test_a_car_without_a_gun_field_keeps_the_old_rule(self):
        self.assertTrue(
            energy_guard.state_is_charging(_state(7200, slow_charge_port_status=2))
        )

    def test_the_cars_own_charging_state_always_wins(self):
        charging = dict(UNPLUGGED, charging_state=2)
        self.assertTrue(energy_guard.state_is_charging(_state(0, **charging)))


class ForceUploadMissed(unittest.TestCase):
    def test_none_sent_is_undecided(self):
        self.assertIsNone(poll_status.force_upload_missed(None, None, 1000.0))

    def test_too_recent_is_undecided(self):
        self.assertIsNone(poll_status.force_upload_missed(995.0, 900.0, 1000.0))

    def test_a_full_state_since_is_an_answer(self):
        self.assertFalse(poll_status.force_upload_missed(940.0, 941.0, 1000.0))

    def test_nothing_since_is_a_miss(self):
        self.assertTrue(poll_status.force_upload_missed(940.0, 900.0, 1000.0))
        self.assertTrue(poll_status.force_upload_missed(940.0, None, 1000.0))


def _periodic_query(ns):
    node = next(
        n for n in ast.walk(INIT_TREE)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_send_periodic_query"
    )
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<xpeng_init>", "exec"), ns)
    return ns["_send_periodic_query"]


class ThePeriodicQueryStopsWaking(unittest.IsolatedAsyncioTestCase):
    """Restored "charging", and a car that never answers."""

    def setUp(self):
        self.now = 100_000.0
        self.sent = []
        self.coordinator = SimpleNamespace(
            vehicle_parked=True,
            is_charging=True,
            external_charging_hint=False,
            last_full_at=None,
            motion_evidence_recent=lambda: False,
            set_poll_status=lambda **kw: None,
        )

        async def executor(fn, *args):
            return fn(*args)

        mqtt = SimpleNamespace(
            send_command=lambda vin, st, content, mt: self.sent.append("force"),
            send_query=lambda vin: self.sent.append("passive"),
        )
        self.timer = {"last_sent": self.now}
        ns = {
            "time": SimpleNamespace(time=lambda: self.now),
            "poll_status": poll_status,
            "coordinator": self.coordinator,
            "query_timer_state": self.timer,
            "scan_interval": 60,
            "parked_scan_interval": 3600,
            "hass": SimpleNamespace(async_add_executor_job=executor),
            "mqtt_client": mqtt,
            "vin": "TESTVIN",
            "_LOGGER": logging.getLogger("xpeng.test"),
        }
        self.query = _periodic_query(ns)

    async def _minutes(self, n):
        for _ in range(n):
            self.now += 60
            await self.query(None)

    async def test_three_unanswered_wakes_then_only_passive(self):
        await self._minutes(10)
        self.assertEqual(self.sent[:3], ["force"] * 3)
        self.assertEqual(self.sent[3:], ["passive"] * 7)

    async def test_an_answer_brings_the_force_upload_back(self):
        await self._minutes(5)
        self.coordinator.last_full_at = self.now + 1  # a passive query answered
        await self._minutes(2)
        self.assertEqual(self.sent[-2:], ["force", "force"])

    async def test_a_car_that_answers_is_asked_every_minute(self):
        for _ in range(5):
            self.now += 60
            await self.query(None)
            self.coordinator.last_full_at = self.now + 1
        self.assertEqual(self.sent, ["force"] * 5)


if __name__ == "__main__":
    unittest.main()
