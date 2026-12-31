#!/usr/bin/env python3
"""Exercise entity methods without installing or connecting to Home Assistant."""
import __future__
import ast
import asyncio
from collections import deque
import importlib.util
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

COMP = Path(__file__).resolve().parents[1] / "custom_components/xpeng"

class Entity:
    _vin = "TEST_VEHICLE"
    def __init__(self, coordinator):
        self.coordinator = coordinator
    def _get_nested_value(self, path):
        return self.coordinator.raw
    def _guard(self):
        pass

class HAError(Exception):
    def __init__(self, **kwargs):
        self.translation_key = kwargs.get("translation_key")
        super().__init__(self.translation_key)


class Refused(HAError):
    """Stand-in for command_execution.VehicleCommandRejected (car said no)."""

    def __init__(self, code=8, **kwargs):
        super().__init__(**kwargs)
        self.code = code

def load_class(name, filename, **namespace):
    tree = ast.parse((COMP / filename).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    ns = dict(XPengEntity=Entity, SensorEntity=object, SelectEntity=object,
              _LOGGER=logging.getLogger("test.select"),
              SensorDeviceClass=SimpleNamespace(ENUM="enum"),
              EntityCategory=SimpleNamespace(DIAGNOSTIC="diagnostic"),
              GROUP_COMFORT="comfort", DOMAIN="xpeng", asyncio=asyncio,
              HomeAssistantError=HAError, ServiceValidationError=HAError)
    ns.update(namespace)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(COMP / filename), "exec",
                 flags=__future__.annotations.compiler_flag), ns)
    return ns[name]

class EnumSensorValues(unittest.TestCase):
    def sensor(self, raw, device_class="enum", fn=None):
        cls = load_class("XPengSensor", "sensor.py")
        desc = SimpleNamespace(key="test", value_path="test", value_fn=fn,
                               device_class=device_class, options=["Closed", "Open", "Connected"])
        return cls(SimpleNamespace(raw=raw), desc)

    def test_charge_port_sentinel_is_unknown_instead_of_invalid_enum(self):
        self.assertIsNone(self.sensor(-1, fn=lambda v: f"Unknown ({v})").native_value)
    def test_valid_enum_is_preserved(self):
        self.assertEqual(self.sensor("Connected").native_value, "Connected")
    def test_missing_data_stays_unknown(self):
        self.assertIsNone(self.sensor(None).native_value)
    def test_numeric_sensor_is_not_restricted_by_enum_options(self):
        self.assertEqual(self.sensor(74, device_class="battery").native_value, 74)

class SeatPublication(unittest.IsolatedAsyncioTestCase):
    def seat(self, results, *, position=1, model=None):
        calls = []
        def send(*args):
            calls.append(args)
            return results.pop(0)
        async def confirmed(hass, client, vin, subsystem, content):
            result = send(vin, subsystem, content)
            if isinstance(result, Exception):
                raise result
            if not result:
                raise HAError(translation_key="command_not_sent")
        cls = load_class(
            "XPengSeatSelect", "select.py",
            async_send_confirmed=confirmed,
            VehicleCommandRejected=Refused,
        )
        entity = cls(SimpleNamespace(vehicle_type_code=model), SimpleNamespace(send_command=send),
                     "driver_seat_heat_select", "mdi:car-seat-heater",
                     position, "seat", ["Off", "Heat 3"], {"Off": (0, 1), "Heat 3": (3, 1)})
        async def executor(fn, *args):
            return fn(*args)
        entity.hass = SimpleNamespace(async_add_executor_job=executor)
        return entity, calls

    async def test_passenger_mapping_uses_the_model_at_send_time(self):
        # FJ (P7+), FF (G6 Facelift, issue #38) and EA (G9, issue #64) address
        # the front passenger seat as cmd_type 2; every other measured car uses 0.
        for model in ("FJ", "FF", "ff", "EA", "ea", "UNKNOWN", None):
            for position in (0, 1, 3, 4):
                with self.subTest(model=model, position=position):
                    seat, calls = self.seat([True], position=position)
                    # The real startup discovers the model after construction.
                    seat.coordinator.vehicle_type_code = model
                    await seat.async_select_option("Off")
                    remapped = str(model or "").strip().upper() in ("FJ", "FF", "EA")
                    expected = 2 if remapped and position == 0 else position
                    self.assertEqual(calls[0][2]["cmd_type"], expected)

    async def test_the_remapped_off_first_and_level_share_the_position(self):
        """Both steps of a level change use the same (remapped) cmd_type."""
        for model in ("FJ", "FF", "EA"):
            with self.subTest(model=model):
                seat, calls = self.seat([True, True], position=0)
                seat.coordinator.vehicle_type_code = model
                with patch.object(asyncio, "sleep", new_callable=AsyncMock):
                    await seat.async_select_option("Heat 3")
                self.assertEqual([c[2] for c in calls], [
                    {"cmd_type": 2, "mode": 0, "cmd_value": 1},
                    {"cmd_type": 2, "mode": 3, "cmd_value": 1}])

    async def test_invalid_option_never_sends_off(self):
        seat, calls = self.seat([])
        with self.assertRaises(HAError) as raised:
            await seat.async_select_option("Unexpected")
        self.assertEqual(raised.exception.translation_key, "invalid_seat_option")
        self.assertEqual(calls, [])

    async def test_failed_preparatory_publish_stops_the_sequence(self):
        seat, calls = self.seat([False])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(HAError) as raised:
                await seat.async_select_option("Heat 3")
        self.assertEqual(raised.exception.translation_key, "command_not_sent")
        self.assertEqual(len(calls), 1)
        sleep.assert_not_awaited()

    async def test_failed_level_publish_is_reported(self):
        seat, calls = self.seat([True, False])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(HAError):
                await seat.async_select_option("Heat 3")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])

    async def test_a_refused_off_first_reset_still_sends_the_requested_level(self):
        """Issue #38: a G6 FL's front passenger refuses `mode 0` with code 8.

        The reset is a courtesy, not the request. Aborting on its refusal left
        the seat looking dead, because the level command was never sent at all.
        """
        seat, calls = self.seat([Refused(code=8), True], position=0)
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await seat.async_select_option("Heat 3")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])
        sleep.assert_not_awaited()

    async def test_a_refused_level_is_still_reported(self):
        """If the level itself is refused, the feature really is unsupported."""
        seat, calls = self.seat([True, Refused(code=8)], position=0)
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(Refused):
                await seat.async_select_option("Heat 3")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])

    async def test_an_explicit_off_is_a_request_and_reports_its_refusal(self):
        """`Off` is not a reset - refusing it must reach the caller."""
        seat, calls = self.seat([Refused(code=8)], position=0)
        with self.assertRaises(Refused):
            await seat.async_select_option("Off")
        self.assertEqual(len(calls), 1)

    async def test_timeout_on_requested_level_is_not_reported_as_success(self):
        seat, calls = self.seat([True, HAError(translation_key="command_not_confirmed")])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(HAError) as raised:
                await seat.async_select_option("Heat 3")
        self.assertEqual(raised.exception.translation_key, "command_not_confirmed")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])

    async def test_success_preserves_the_measured_command_encoding(self):
        seat, calls = self.seat([True, True])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            await seat.async_select_option("Heat 3")
        self.assertEqual([c[2] for c in calls], [
            {"cmd_type": 1, "mode": 0, "cmd_value": 1},
            {"cmd_type": 1, "mode": 3, "cmd_value": 1}])

spec = importlib.util.spec_from_file_location("feedback_errors", COMP / "xpeng_errors.py")
errors = importlib.util.module_from_spec(spec)
spec.loader.exec_module(errors)

class EnglishFeedback(unittest.TestCase):
    def test_supported_response_codes_have_english_messages(self):
        self.assertEqual(errors.command_response_message(200), "Command accepted")
        self.assertIn("not supported", errors.command_response_message(8))
        self.assertIn("13023", errors.command_response_message(13023))

    def test_sensor_translates_display_and_preserves_vendor_message(self):
        cls = load_class("XPengCommandFeedbackSensor", "sensor.py",
                         command_response_message=errors.command_response_message)
        fb = {"code": 8, "message": "Nicht unterstützt für dieses Fahrzeug"}
        sensor = cls(SimpleNamespace(last_command_feedback=fb, command_feedback_count=1,
                                     command_feedbacks=deque([fb])))
        self.assertIn("not supported", sensor.native_value)
        self.assertEqual(sensor.extra_state_attributes["message"], fb["message"])

if __name__ == "__main__":
    unittest.main()
