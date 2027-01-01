#!/usr/bin/env python3
"""Issue #86: parked-consumption day boundaries use HA's configured timezone.

    python3 tests/test_parked_consumption_timezone.py
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import time
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG_DIR = _component.component_dir()
_component.assert_is_default_target()


class _CoordinatorBase:
    def __class_getitem__(cls, item):  # noqa: N805
        return cls

    def __init__(self, *args, **kwargs):
        pass


def _load_coordinator():
    ha = types.ModuleType("homeassistant")
    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    core.callback = lambda fn: fn
    helpers = types.ModuleType("homeassistant.helpers")
    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.Store = type("Store", (), {})
    upd = types.ModuleType("homeassistant.helpers.update_coordinator")
    upd.DataUpdateCoordinator = _CoordinatorBase
    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.storage"] = storage
    sys.modules["homeassistant.helpers.update_coordinator"] = upd
    ha.core = core
    ha.helpers = helpers

    pkg = types.ModuleType("custom_components")
    pkg.__path__ = []
    xpkg = types.ModuleType("custom_components.xpeng")
    xpkg.__path__ = [str(PKG_DIR)]
    sys.modules["custom_components"] = pkg
    sys.modules["custom_components.xpeng"] = xpkg
    const = types.ModuleType("custom_components.xpeng.const")
    const.DOMAIN = "xpeng"
    sys.modules["custom_components.xpeng.const"] = const
    for name in ("command_policy", "vin_descriptor", "coordinator"):
        spec = importlib.util.spec_from_file_location(
            f"custom_components.xpeng.{name}", PKG_DIR / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"custom_components.xpeng.{name}"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["custom_components.xpeng.coordinator"]


coordinator = _load_coordinator()


class _Clock(datetime):
    fixed_utc = datetime(2026, 3, 29, 0, 30, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.fixed_utc.replace(tzinfo=None)
        return cls.fixed_utc.astimezone(tz)


class _Base(unittest.TestCase):
    def setUp(self):
        self._real_datetime = coordinator.datetime
        coordinator.datetime = _Clock

    def tearDown(self):
        coordinator.datetime = self._real_datetime

    def _coord(self, tz_name="Europe/Zurich"):
        c = object.__new__(coordinator.XPengDataCoordinator)
        c.hass = types.SimpleNamespace(
            config=types.SimpleNamespace(time_zone=tz_name)
        )
        c._configured_time_zone = tz_name
        c.usable_battery_kwh = 87.5
        c.parked_consumption_day = date(2026, 3, 28)
        c.parked_consumption_kwh = 1.0
        c.parked_soc_drop_pct = 1.0
        c.parked_consumption_yesterday_kwh = None
        c.parked_consumption_last_reset = datetime(
            2026, 3, 28, tzinfo=ZoneInfo(tz_name)
        )
        c._parked_ref_soc = None
        c._parked_ref_time = None
        c._persist_state = lambda: None
        return c


class DayStartTest(_Base):
    def test_dst_transition_days_use_the_offset_at_midnight(self):
        c = self._coord("Europe/Zurich")
        spring = c._day_start(date(2026, 3, 29))
        fall = c._day_start(date(2026, 10, 25))
        ordinary = c._day_start(date(2026, 12, 31))
        self.assertEqual(spring.utcoffset(), timedelta(hours=1))
        self.assertEqual(fall.utcoffset(), timedelta(hours=2))
        self.assertEqual(ordinary.utcoffset(), timedelta(hours=1))
        self.assertEqual(
            spring.timestamp(),
            datetime(2026, 3, 29, tzinfo=ZoneInfo("Europe/Zurich")).timestamp(),
        )
        self.assertEqual(
            fall.timestamp(),
            datetime(2026, 10, 25, tzinfo=ZoneInfo("Europe/Zurich")).timestamp(),
        )

    def test_the_process_timezone_does_not_change_the_configured_midnight(self):
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            c = self._coord("Europe/Zurich")
            got = c._day_start(date(2026, 3, 29))
            self.assertEqual(got.utcoffset(), timedelta(hours=1))
            self.assertEqual(
                got.timestamp(),
                datetime(
                    2026, 3, 29, tzinfo=ZoneInfo("Europe/Zurich")
                ).timestamp(),
            )
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            if hasattr(time, "tzset"):
                time.tzset()

    def test_local_today_uses_the_configured_date_not_the_process_date(self):
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        if hasattr(time, "tzset"):
            time.tzset()
        try:
            # 23:30 UTC on the 29th is already 01:30 on the 30th in Zurich
            # (summer time) but still 16:30 on the 29th in Los Angeles.
            _Clock.fixed_utc = datetime(2026, 3, 29, 23, 30, tzinfo=timezone.utc)
            self.assertEqual(self._coord("Europe/Zurich")._local_today(),
                             date(2026, 3, 30))
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            if hasattr(time, "tzset"):
                time.tzset()


class ResetRestoreTest(_Base):
    def test_reset_is_idempotent_and_stores_the_configured_midnight(self):
        # 23:30 UTC on the 28th is 00:30 on the 29th in Zurich (+01 until 01:00).
        _Clock.fixed_utc = datetime(2026, 3, 28, 23, 30, tzinfo=timezone.utc)
        c = self._coord("Europe/Zurich")
        self.assertTrue(c.reset_parked_consumption_daily())
        self.assertEqual(c.parked_consumption_day, date(2026, 3, 29))
        self.assertEqual(c.parked_consumption_yesterday_kwh, 1.0)
        self.assertEqual(c.parked_consumption_kwh, 0.0)
        self.assertEqual(
            c.parked_consumption_last_reset,
            datetime(2026, 3, 29, tzinfo=ZoneInfo("Europe/Zurich")),
        )
        self.assertEqual(
            c.parked_consumption_last_reset.utcoffset(), timedelta(hours=1)
        )
        self.assertFalse(c.reset_parked_consumption_daily())

    def test_restore_keeps_today_and_carries_yesterday_forward(self):
        _Clock.fixed_utc = datetime(2026, 3, 28, 23, 30, tzinfo=timezone.utc)
        today = date(2026, 3, 29)
        c = self._coord()
        c.parked_consumption_day = None
        c.parked_consumption_kwh = 0.0
        c.parked_soc_drop_pct = 0.0
        c._restore_parked_consumption({"day": "2026-03-29", "kwh": 2.5,
                                       "soc_drop": 1.5, "yesterday": 0.75})
        self.assertEqual(c.parked_consumption_day, today)
        self.assertEqual(c.parked_consumption_kwh, 2.5)
        self.assertEqual(c.parked_consumption_yesterday_kwh, 0.75)
        self.assertEqual(
            c.parked_consumption_last_reset,
            datetime(2026, 3, 29, tzinfo=ZoneInfo("Europe/Zurich")),
        )

        c2 = self._coord()
        c2.parked_consumption_day = None
        c2._restore_parked_consumption({"day": "2026-03-28", "kwh": 3.0,
                                        "soc_drop": 2.0})
        self.assertEqual(c2.parked_consumption_day, today)
        self.assertEqual(c2.parked_consumption_yesterday_kwh, 3.0)
        self.assertEqual(
            c2.parked_consumption_last_reset,
            datetime(2026, 3, 29, tzinfo=ZoneInfo("Europe/Zurich")),
        )


class MidnightGapTest(_Base):
    def test_a_soc_drop_spanning_midnight_is_not_allocated_to_today(self):
        c = self._coord("Europe/Zurich")
        # Reference at 23:00 local on the 28th (22:00Z); the new sample is
        # 00:30 local on the 29th (23:30Z the previous UTC day).
        c._parked_ref_soc = 60.0
        c._parked_ref_time = datetime(2026, 3, 28, 22, 0, tzinfo=timezone.utc)
        _Clock.fixed_utc = datetime(2026, 3, 28, 23, 30, tzinfo=timezone.utc)
        c._accumulate_parked_soc(59.0, parked=True, charging=False, source="test")
        self.assertEqual(c.parked_consumption_day, date(2026, 3, 29))
        self.assertEqual(c.parked_consumption_yesterday_kwh, 1.0)
        self.assertEqual(c.parked_consumption_kwh, 0.0)
        self.assertEqual(c.parked_soc_drop_pct, 0.0)
        self.assertEqual(c._parked_ref_soc, 59.0)
        self.assertEqual(c._parked_ref_time, _Clock.fixed_utc)

        # A drop entirely inside the 29th is counted normally.
        _Clock.fixed_utc = datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc)
        c._accumulate_parked_soc(58.0, parked=True, charging=False, source="test")
        self.assertAlmostEqual(c.parked_consumption_kwh, 0.875, places=6)
        self.assertEqual(c.parked_soc_drop_pct, 1.0)

    def test_a_drop_spanning_midnight_before_a_drive_is_not_counted_either(self):
        c = self._coord("Europe/Zurich")
        c._parked_ref_soc = 60.0
        c._parked_ref_time = datetime(2026, 3, 28, 22, 0, tzinfo=timezone.utc)
        _Clock.fixed_utc = datetime(2026, 3, 28, 23, 30, tzinfo=timezone.utc)
        c._accumulate_parked_soc(59.0, parked=False, charging=False, source="test")
        self.assertEqual(c.parked_consumption_kwh, 0.0)
        self.assertEqual(c.parked_soc_drop_pct, 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
