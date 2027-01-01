#!/usr/bin/env python3
"""Drive, car-on and charge detection when the push stream is quiet."""
from __future__ import annotations

import ast
import asyncio
import logging
from types import SimpleNamespace
import unittest

import _component
from test_mqtt_state_delivery import _client, _Msg, _state

INIT_TREE = ast.parse(_component.module_path("__init__.py").read_text(encoding="utf-8"))


class StubsAfterARestMergeAreNotData(unittest.TestCase):
    """Empty acks after adopt_state() must not reset the staleness clock."""

    def test_empty_instant_without_interval_is_ignored_after_adoption(self):
        client, calls = _client()
        client.adopt_state({"code": 200, "instant": {"charge": {"battery_soc": 63}}})
        before = client.last_meaningful_state_ts
        client._on_message(None, None, _Msg(_state(instant={})))
        self.assertEqual(calls, [])
        self.assertEqual(client.last_meaningful_state_ts, before)

    def test_a_repeated_interval_with_an_empty_instant_is_ignored(self):
        client, calls = _client()
        interval = {"drive": {"speed": "0.000000"}}
        client._on_message(None, None, _Msg(_state(instant={"charge": {"battery_soc": 63}}, interval=interval)))
        self.assertEqual(len(calls), 1)
        client._on_message(None, None, _Msg(_state(instant={}, interval=interval)))
        self.assertEqual(len(calls), 1)

    def test_a_changed_interval_with_an_empty_instant_is_still_data(self):
        client, calls = _client()
        client._on_message(None, None, _Msg(_state(instant={"charge": {"battery_soc": 63}},
                                                   interval={"drive": {"speed": "0.000000"}})))
        client._on_message(None, None, _Msg(_state(instant={}, interval={"drive": {"speed": "31.5"}})))
        self.assertEqual(len(calls), 2)


class DriveDataFlag(unittest.TestCase):
    """A frame without a drive block must not let the old gear clear motion."""

    def test_the_flag_follows_the_frame_not_the_baseline(self):
        client, calls = _client({"code": 200, "instant": {"drive": {"shift_state": 4}}})
        client._on_message(None, None, _Msg(_state(instant={"charge": {"battery_soc": 63}})))
        self.assertFalse(calls[-1]["has_drive_data"])
        client._on_message(None, None, _Msg(_state(instant={"drive": {"shift_state": 1}})))
        self.assertTrue(calls[-1]["has_drive_data"])


class PositionFreshnessFlags(unittest.TestCase):
    """Issue #76: a merged partial's cached GPS is not a new observation."""

    CACHED = {
        "code": 200,
        "instant": {"charge": {"battery_soc": 64}},
        "interval": {"drive": {
            "latitude": 10.0, "longitude": 20.0, "coordValid": True,
        }},
    }

    def test_an_energy_only_partial_carries_the_old_pair_but_no_fresh_fix(self):
        client, calls = _client(self.CACHED)
        client._on_message(None, None, _Msg(_state(
            instant={"charge": {"battery_soc": 65}}
        )))
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[-1]["has_fresh_position"])
        self.assertFalse(calls[-1]["has_interval_drive"])
        drive = calls[-1]["msg_content"]["interval"]["drive"]
        self.assertEqual((drive["latitude"], drive["longitude"]), (10.0, 20.0))

    def test_a_partial_reporting_the_same_coordinates_is_a_new_fix(self):
        client, calls = _client(self.CACHED)
        client._on_message(None, None, _Msg(_state(
            instant={"charge": {"battery_soc": 65}},
            interval={"drive": {
                "latitude": 10.0, "longitude": 20.0, "coordValid": True,
            }},
        )))
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[-1]["has_fresh_position"])
        self.assertTrue(calls[-1]["has_interval_drive"])

    def test_a_half_coordinate_update_keeps_the_last_complete_pair(self):
        client, calls = _client(self.CACHED)
        client._on_message(None, None, _Msg(_state(
            instant={"charge": {"battery_soc": 65}},
            interval={"drive": {"latitude": 11.0}},
        )))
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[-1]["has_fresh_position"])
        drive = calls[-1]["msg_content"]["interval"]["drive"]
        self.assertEqual((drive["latitude"], drive["longitude"]), (10.0, 20.0))


class IntervalDriveFlag(unittest.TestCase):
    """The car's speed as it sets off comes only in the interval (issue #51)."""

    def test_the_flag_follows_a_change_the_frame_made(self):
        client, calls = _client()
        client._on_message(None, None, _Msg(_state(
            instant={"drive": {"shift_state": 4}},
            interval={"drive": {"speed": "0.000000"}},
        )))
        client._on_message(None, None, _Msg(_state(
            instant={}, interval={"drive": {"speed": "1.690000"}}
        )))
        self.assertFalse(calls[-1]["has_drive_data"])
        self.assertTrue(calls[-1]["has_interval_drive"])
        # Merged onto the held interval, but not reported by this frame.
        client._on_message(None, None, _Msg(_state(instant={"door": {"driver_door_lock_st": 0}})))
        self.assertFalse(calls[-1]["has_interval_drive"])


class CarPowerState(unittest.TestCase):
    def test_ignition_or_power_mode_means_on(self):
        for power, expected in (
            ({"car_igon_state": 2, "power_mode": 1}, True),
            ({"car_igon_state": 0, "power_mode": 1}, True),
            ({"car_igon_state": 2, "power_mode": 0}, True),
            ({"car_igon_state": 0, "power_mode": 0}, False),
        ):
            with self.subTest(power=power):
                client, _calls = _client()
                client._on_message(None, None, _Msg(_state(instant={"power": power})))
                self.assertIs(client.car_power_on, expected)
                self.assertGreater(client.car_power_report_ts, 0)

    def test_a_frame_without_power_keeps_the_last_report(self):
        client, _calls = _client()
        client._on_message(None, None, _Msg(_state(instant={"power": {"car_igon_state": 2}})))
        ts = client.car_power_report_ts
        client._on_message(None, None, _Msg(_state(instant={"charge": {"battery_soc": 60}})))
        self.assertTrue(client.car_power_on)
        self.assertEqual(client.car_power_report_ts, ts)


def _awake_poll_namespace():
    nodes = [n for n in ast.walk(INIT_TREE)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in ("_awake_reason", "_awake_car_poll")]
    module = ast.Module(body=nodes, type_ignores=[])
    ns = {"_LOGGER": logging.getLogger("xpeng.test")}
    exec(compile(ast.fix_missing_locations(module), "<xpeng_init>", "exec"), ns)
    return ns


class CarOnPoll(unittest.IsolatedAsyncioTestCase):
    """Car awake: the stream is quiet, so ask every tick until it is asleep."""

    def setUp(self):
        self.now = 100_000.0
        self.sent = []
        self.reconnects = []
        self.ns = _awake_poll_namespace()

        async def executor(fn, *args):
            return fn(*args)

        async def reconnect(reason):
            self.reconnects.append(reason)
            return True

        self.client = SimpleNamespace(
            connected=True, car_power_on=True, car_power_report_ts=self.now - 120,
            last_meaningful_state_ts=self.now - 120, last_msg_ts=self.now - 3600,
            drive_report_ts=self.now - 120, power_changed_ts=self.now - 120,
            send_command=lambda *args: self.sent.append(args),
        )
        self.can_wake = True
        self.instant = {"hvac": {"hvac_on": 0}, "door": {"driver_door_lock_st": 1}}
        self.coordinator = SimpleNamespace(
            data={"msg_content": {"instant": self.instant}},
            command_policy=SimpleNamespace(can_wake=lambda: self.can_wake),
            vehicle_parked=False,
        )
        self.query_timer = {"last_sent": 0.0}
        self.presence = {"lock": 1, "unlocked_at": 0.0, "reason": None}
        self.ns.update(
            time=SimpleNamespace(time=lambda: self.now), vin="TESTVIN",
            mqtt_client=self.client, coordinator=self.coordinator,
            hass=SimpleNamespace(async_add_executor_job=executor),
            presence_state=self.presence, query_timer_state=self.query_timer,
            _reconnect_for_awake_poll=reconnect,
            watchdog_state={"awake_poll_started": 0.0, "awake_poll_last_send": 0.0,
                            "awake_poll_misses": 0, "awake_poll_stopped_at": 0.0,
                            "awake_poll_stopped_by_cap": False,
                            "awake_poll_reason": None,
                            "last_reconnect": self.now - 60},
            AWAKE_POLL_MAX_SECONDS=3600, AWAKE_POLL_MAX_MISSES=2,
            AWAKE_POLL_INTERVAL_SECONDS=55, AWAKE_POLL_QUIET_SECONDS=45,
            AWAKE_POLL_READY_INTERVAL_SECONDS=15, AWAKE_POLL_READY_QUIET_SECONDS=10,
            AWAKE_UNLOCK_WINDOW_SECONDS=600, AWAKE_POLL_RECONNECT_AFTER_SECONDS=600,
        )

    async def tick(self, answered=True, step=60):
        before = len(self.sent)
        await self.ns["_awake_car_poll"]()
        if answered and len(self.sent) > before:
            self.client.car_power_report_ts = self.now + 0.4
            self.client.last_meaningful_state_ts = self.now + 0.4
            self.client.drive_report_ts = self.now + 0.4
        self.now += step

    async def test_polls_every_tick_while_on_and_quiet(self):
        for _ in range(3):
            await self.tick()
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[0], ("TESTVIN", 19, {"cmd_type": 2}, 2))

    async def test_stops_when_the_car_reports_off(self):
        await self.tick()
        self.client.car_power_on = False
        await self.tick()
        await self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.ns["watchdog_state"]["awake_poll_started"], 0.0)

    async def test_climate_on_polls_while_the_car_is_off(self):
        """Pre-heating before a drive: the car is awake but not switched on."""
        self.client.car_power_on = False
        self.instant["hvac"]["hvac_on"] = 1
        await self.tick()
        await self.tick()
        self.assertEqual(len(self.sent), 2)
        self.client.car_power_on = True      # someone got in
        await self.tick()
        self.instant["hvac"]["hvac_on"] = 0
        self.client.car_power_on = False     # switched off again, climate off
        await self.tick()
        self.assertEqual(len(self.sent), 3)

    async def test_a_fresh_unlock_polls_an_old_one_does_not(self):
        self.client.car_power_on = False
        self.instant["door"]["driver_door_lock_st"] = 0
        self.presence["unlocked_at"] = self.now - 30
        await self.tick()
        self.assertEqual(len(self.sent), 1)
        self.now = self.presence["unlocked_at"] + 601
        await self.tick()
        self.assertEqual(len(self.sent), 1)

    async def test_locking_ends_the_unlock_episode(self):
        self.client.car_power_on = False
        self.instant["door"]["driver_door_lock_st"] = 0
        self.presence["unlocked_at"] = self.now - 30
        await self.tick()
        self.instant["door"]["driver_door_lock_st"] = 1
        await self.tick()
        self.assertEqual(len(self.sent), 1)

    async def test_an_old_session_is_rebuilt_before_the_first_request(self):
        self.ns["watchdog_state"]["last_reconnect"] = self.now - 3600
        await self.tick()
        await self.tick()
        self.assertEqual(len(self.reconnects), 1)
        self.assertEqual(len(self.sent), 2)

    async def test_a_recent_session_is_used_as_it_is(self):
        await self.tick()
        self.assertEqual(self.reconnects, [])

    async def test_climate_partials_do_not_hold_off_the_poll(self):
        """Pre-heating streams climate-only partials; they say nothing about
        whether the car has been switched on, so the poll keeps asking."""
        self.client.car_power_on = False
        self.instant["hvac"]["hvac_on"] = 1
        for _ in range(3):
            await self.tick()
            self.client.last_meaningful_state_ts = self.now - 20
            self.client.last_msg_ts = self.now - 20
        self.assertEqual(len(self.sent), 3)

    async def test_a_session_that_is_delivering_is_not_rebuilt(self):
        self.ns["watchdog_state"]["last_reconnect"] = self.now - 3600
        self.client.last_msg_ts = self.now - 85
        await self.tick()
        self.assertEqual(self.reconnects, [])
        self.assertEqual(len(self.sent), 1)

    async def test_on_in_p_it_asks_every_20_seconds(self):
        """Switched on in P: the shift into gear is next, and the car often keeps
        it to itself. Door and seat partials do not hold the poll off."""
        self.coordinator.vehicle_parked = True
        for _ in range(9):          # 90 s on a 10 s tick
            await self.tick(step=10)
            self.client.last_meaningful_state_ts = self.now - 2
        self.assertEqual(len(self.sent), 5)   # t = 0, 20, 40, 60, 80

    async def test_waiting_for_switch_on_it_asks_once_a_minute(self):
        self.client.car_power_on = False
        self.instant["hvac"]["hvac_on"] = 1
        for _ in range(12):         # 120 s on a 10 s tick
            await self.tick(step=10)
        self.assertEqual(len(self.sent), 2)   # t = 0, 60
        self.assertEqual(self.ns["watchdog_state"]["awake_poll_misses"], 0)

    async def test_the_periodic_query_while_driving_is_not_doubled(self):
        """Driving: the periodic query force-uploads every minute, and the
        stream is 'quiet' (>45 s) just before each one. The poll stays out."""
        for i in range(18):         # 180 s on a 10 s tick
            if i % 6 == 0:          # periodic query at t = 0, 60, 120
                self.query_timer["last_force_upload"] = self.now - 3
                self.client.drive_report_ts = self.now - 2.6
                self.client.car_power_report_ts = self.now - 2.6
            await self.tick(answered=False, step=10)
        self.assertEqual(self.sent, [])

    async def test_once_the_periodic_query_stops_the_poll_takes_over(self):
        self.query_timer["last_force_upload"] = self.now - 0.02
        await self.tick(step=10)
        self.assertEqual(self.sent, [])
        for _ in range(6):
            await self.tick(step=10)
        self.assertEqual(len(self.sent), 1)   # at t = 60, once 55 s passed

    async def test_in_p_a_periodic_force_upload_still_leaves_the_20s_cadence(self):
        self.coordinator.vehicle_parked = True
        self.query_timer["last_force_upload"] = self.now - 0.02
        await self.tick(step=10)
        await self.tick(step=10)
        self.assertEqual(self.sent, [])
        await self.tick(step=10)
        self.assertEqual(len(self.sent), 1)   # at t = 20

    async def test_does_not_poll_while_the_stream_flows(self):
        self.client.drive_report_ts = self.now - 5
        await self.tick()
        self.assertEqual(self.sent, [])

    async def test_two_unanswered_requests_stop_the_episode(self):
        for _ in range(5):
            await self.tick(answered=False)
        self.assertEqual(len(self.sent), 2)
        # A fresh "on" report starts a new episode.
        self.client.car_power_report_ts = self.now
        self.client.last_meaningful_state_ts = self.now - 60
        await self.tick()
        self.assertEqual(len(self.sent), 3)

    async def test_the_cap_ends_a_long_episode(self):
        for _ in range(70):
            await self.tick()
        self.assertEqual(len(self.sent), 60)

    async def test_routine_reports_after_the_cap_do_not_restart_it(self):
        """Charging while switched on: the periodic query's answers keep coming."""
        for _ in range(70):
            await self.tick()
        for _ in range(30):
            self.client.car_power_report_ts = self.now - 30
            await self.tick()
        self.assertEqual(len(self.sent), 60)

    async def test_a_power_change_after_the_cap_starts_a_new_episode(self):
        for _ in range(70):
            await self.tick()
        self.client.car_power_report_ts = self.now - 30
        self.client.power_changed_ts = self.now - 30
        await self.tick()
        self.assertEqual(len(self.sent), 61)

    async def test_respects_the_no_wake_setting(self):
        self.can_wake = False
        await self.tick()
        self.assertEqual(self.sent, [])

    async def test_a_drive_restarts_the_cap(self):
        for _ in range(50):
            await self.tick()
        # Driving: the car pushes by itself for two ticks.
        for _ in range(2):
            self.client.drive_report_ts = self.now - 5
            await self.tick()
        self.client.drive_report_ts = self.now - 60
        for _ in range(30):
            await self.tick()
        self.assertEqual(len(self.sent), 80)



class VehicleUpdateHook(unittest.TestCase):
    """Every coordinator update is checked for the first sign of someone at the car."""

    def setUp(self):
        nodes = [n for n in ast.walk(INIT_TREE)
                 if isinstance(n, ast.FunctionDef)
                 and n.name in ("_awake_reason", "_on_vehicle_update")]
        self.ns = {"_LOGGER": logging.getLogger("xpeng.test")}
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                     "<xpeng_init>", "exec"), self.ns)
        self.now = 100_000.0
        self.scheduled = []
        self.instant = {"hvac": {"hvac_on": 0}, "door": {"driver_door_lock_st": 1}}
        self.presence = {"lock": None, "unlocked_at": 0.0, "reason": None}
        self.ns.update(
            time=SimpleNamespace(time=lambda: self.now),
            mqtt_client=SimpleNamespace(car_power_on=False),
            coordinator=SimpleNamespace(data={"msg_content": {"instant": self.instant}}),
            presence_state=self.presence, AWAKE_UNLOCK_WINDOW_SECONDS=600,
            hass=SimpleNamespace(async_create_task=lambda coro: (self.scheduled.append(1), coro.close())),
            _awake_car_poll_locked=lambda: asyncio.sleep(0),
        )

    def update(self):
        self.ns["_on_vehicle_update"]()

    def test_locked_to_unlocked_starts_a_check_at_once(self):
        self.update()
        self.assertEqual(self.scheduled, [])
        self.instant["door"]["driver_door_lock_st"] = 0
        self.update()
        self.assertEqual(self.presence["unlocked_at"], self.now)
        self.assertEqual(len(self.scheduled), 1)
        self.update()
        self.assertEqual(len(self.scheduled), 1, "the same sign must not re-trigger")

    def test_unlocked_at_startup_is_not_a_fresh_unlock(self):
        self.instant["door"]["driver_door_lock_st"] = 0
        self.update()
        self.assertEqual(self.scheduled, [])

    def test_climate_on_and_then_switched_on_each_trigger(self):
        self.instant["hvac"]["hvac_on"] = 1
        self.update()
        self.ns["mqtt_client"].car_power_on = True
        self.update()
        self.assertEqual(len(self.scheduled), 2)


if __name__ == "__main__":
    unittest.main()


class ChargeEvidence(unittest.IsolatedAsyncioTestCase):
    """The widget SOC going up is the first sign of a charge the car keeps quiet about."""

    def _coordinator(self, charging=False, parked=None):
        import test_command_state_merge as _csm

        class _Coord(_csm.coordinator.XPengDataCoordinator):
            vehicle_parked = parked

        coord = object.__new__(_Coord)
        coord._widget_soc_logged = True
        coord._last_widget_soc = None
        coord._last_widget_soc_at = 0.0
        coord.last_energy_data_timestamp = None
        coord._last_widget_range = None
        coord._last_widget_range_at = 0.0
        charge = {"charging_state": 2 if charging else 0}
        coord._last_full_data = {"msg_content": {"instant": {"charge": charge}}}
        coord._accumulate_parked_soc = lambda *a, **k: None
        self.calls = []
        coord.on_charge_evidence = lambda: self.calls.append(1)
        return coord

    def test_a_rise_while_parked_asks_for_a_full_state(self):
        coord = self._coordinator()
        coord.observe_widget_soc({"charge": {"battery_soc": 61}})
        coord.observe_widget_soc({"charge": {"battery_soc": 61}})
        self.assertEqual(self.calls, [])
        coord.observe_widget_soc({"charge": {"battery_soc": 62}})
        self.assertEqual(self.calls, [1])

    def test_the_cars_newer_full_state_is_the_reference(self):
        """An old widget sample (82 %) is not what the car last said (86 %)."""
        from datetime import datetime, timezone
        coord = self._coordinator()
        coord.observe_widget_soc({"charge": {"battery_soc": 82}})
        coord._last_widget_soc_at -= 3600
        coord._last_full_data["msg_content"]["instant"]["charge"]["battery_soc"] = 86
        coord.last_energy_data_timestamp = datetime.now(timezone.utc)
        coord.observe_widget_soc({"charge": {"battery_soc": 86}})
        self.assertEqual(self.calls, [])
        coord.observe_widget_soc({"charge": {"battery_soc": 87}})
        self.assertEqual(self.calls, [1])

    def test_a_drop_is_not_evidence(self):
        coord = self._coordinator()
        coord.observe_widget_soc({"charge": {"battery_soc": 62}})
        coord.observe_widget_soc({"charge": {"battery_soc": 61}})
        self.assertEqual(self.calls, [])

    def test_known_charging_or_driving_is_left_alone(self):
        for coord in (self._coordinator(charging=True), self._coordinator(parked=False)):
            coord.observe_widget_soc({"charge": {"battery_soc": 61}})
            coord.observe_widget_soc({"charge": {"battery_soc": 62}})
        self.assertEqual(self.calls, [])

    @staticmethod
    def _w(soc, km):
        return {"charge": {"battery_soc": soc},
                "odometer": {"avalible_driving_distance": km}}

    def test_range_shows_a_charge_before_the_soc_does(self):
        """At ~6 kW a percent of SOC takes ~10 min; the range moves within a few."""
        coord = self._coordinator()
        coord.observe_widget_soc(self._w(81, 354))
        coord.observe_widget_soc(self._w(81, 354))
        self.assertEqual(self.calls, [])
        coord.observe_widget_soc(self._w(81, 355))
        self.assertEqual(self.calls, [1])

    def test_a_range_recalculation_on_waking_is_not_evidence(self):
        coord = self._coordinator()
        coord.observe_widget_soc(self._w(70, 395))
        coord.observe_widget_soc(self._w(70, 422))
        self.assertEqual(self.calls, [])

    def test_range_samples_far_apart_are_not_compared(self):
        coord = self._coordinator()
        coord.observe_widget_soc(self._w(70, 300))
        coord._last_widget_range_at -= 3600
        coord.observe_widget_soc(self._w(70, 301))
        self.assertEqual(self.calls, [])

    def test_range_after_the_cars_own_full_state_starts_again(self):
        """The car's range and the widget's may be in different standards."""
        from datetime import datetime, timezone
        coord = self._coordinator()
        coord.observe_widget_soc(self._w(70, 300))
        coord._last_widget_range_at -= 60
        coord._last_widget_soc_at -= 60
        coord.last_energy_data_timestamp = datetime.now(timezone.utc)
        coord._last_full_data["msg_content"]["instant"]["charge"]["battery_soc"] = 70
        coord.observe_widget_soc(self._w(70, 301))
        self.assertEqual(self.calls, [])

    def test_a_range_rise_while_driving_or_charging_is_left_alone(self):
        for coord in (self._coordinator(charging=True), self._coordinator(parked=False)):
            coord.observe_widget_soc(self._w(61, 300))
            coord.observe_widget_soc(self._w(61, 301))
        self.assertEqual(self.calls, [])

    async def test_the_query_is_one_force_upload_per_gap(self):
        nodes = [n for n in ast.walk(INIT_TREE)
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == "_charge_evidence_query"]
        ns = {"_LOGGER": logging.getLogger("xpeng.test")}
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                     "<xpeng_init>", "exec"), ns)
        now = [100_000.0]
        sent, reconnects = [], []

        async def executor(fn, *args):
            return fn(*args)

        async def reconnect(reason):
            reconnects.append(reason)

        client = SimpleNamespace(connected=True, last_msg_ts=now[0] - 3600,
                                 send_command=lambda *a: sent.append(a))
        coord = SimpleNamespace(is_charging=False,
                                command_policy=SimpleNamespace(can_wake=lambda: True))
        ns.update(time=SimpleNamespace(time=lambda: now[0]), vin="TESTVIN",
                  mqtt_client=client, coordinator=coord,
                  hass=SimpleNamespace(async_add_executor_job=executor),
                  charge_evidence_state={"last_sent": 0.0},
                  watchdog_state={"last_reconnect": now[0] - 3600},
                  _reconnect_for_awake_poll=reconnect,
                  CHARGE_EVIDENCE_MIN_GAP_SECONDS=600,
                  AWAKE_POLL_RECONNECT_AFTER_SECONDS=600)
        await ns["_charge_evidence_query"]()
        self.assertEqual(sent, [("TESTVIN", 19, {"cmd_type": 2}, 2)])
        self.assertEqual(len(reconnects), 1)
        now[0] += 300
        await ns["_charge_evidence_query"]()
        self.assertEqual(len(sent), 1)
        now[0] += 301
        coord.is_charging = True
        await ns["_charge_evidence_query"]()
        self.assertEqual(len(sent), 1)
        coord.is_charging = False
        await ns["_charge_evidence_query"]()
        self.assertEqual(len(sent), 2)
