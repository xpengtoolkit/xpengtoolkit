#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Finding the credentials sensor the scheduler polls, also when it was renamed.

The scheduler renews early only when ``binary_sensor.xpeng_..._credentials_valid``
reads ``off``. The id used to be built from the VIN and taken on trust, so an install
that renamed its entities (``xpeng_g6_*``) polled an entity that did not exist: every
check was a 404, which reads as "still valid", and a dead login waited out the whole
renewal interval (measured 2026-12-22).

The module is imported by path; it reads its options from the Supervisor at import
time and tolerates their absence, so a bare interpreter is enough.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER_PATH = ROOT / "xpeng_renew" / "renew_server.py"


def _load():
    spec = importlib.util.spec_from_file_location("renew_server_entity_test", SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["renew_server_entity_test"] = module
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:  # pragma: no cover - stdlib only today
        raise unittest.SkipTest(f"renew_server.py could not be imported: {exc}")
    return module


server = _load()
VIN = "LXXXXXXXXXX123456"
DEFAULT_ID = "binary_sensor.xpeng_123456_credentials_valid"
RENAMED_ID = "binary_sensor.xpeng_g6_credentials_valid"


def _core(states: dict[str, str], *, down: bool = False):
    """A fake _core_json over a set of entity states."""

    def call(path, payload=None, method="POST"):
        if down:
            return 502, "Bad Gateway"
        if path == "/states":
            return 200, [{"entity_id": e, "state": s} for e, s in states.items()]
        if path.startswith("/states/"):
            entity_id = path[len("/states/"):]
            if entity_id in states:
                return 200, {"entity_id": entity_id, "state": states[entity_id]}
            return 404, '{"message": "Entity not found."}'
        return 404, ""

    return call


class TestCredentialsEntity(unittest.TestCase):
    def setUp(self):
        server._CREDENTIALS_ENTITY.clear()
        self.addCleanup(server._CREDENTIALS_ENTITY.clear)
        patcher = mock.patch.object(server, "_vin_from_pair", return_value=VIN)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_default_id_is_used_when_it_exists(self):
        with mock.patch.object(server, "_core_json", _core({DEFAULT_ID: "on"})):
            self.assertEqual(server._credentials_entity(), DEFAULT_ID)
            self.assertFalse(server._credentials_invalid())

    def test_a_renamed_sensor_is_found_and_a_dead_login_is_seen(self):
        states = {RENAMED_ID: "off", "sensor.xpeng_g6_battery": "51"}
        with mock.patch.object(server, "_core_json", _core(states)):
            self.assertEqual(server._credentials_entity(), RENAMED_ID)
            self.assertTrue(server._credentials_invalid())

    def test_a_dead_login_forces_a_renewal_before_the_interval(self):
        with mock.patch.object(server, "_core_json", _core({RENAMED_ID: "off"})):
            reason = server._renewal_due(0.0, 6000.0, server._credentials_invalid())
        self.assertEqual(reason, "credentials already invalid")

    def test_home_assistant_down_settles_on_nothing_and_asks_again(self):
        with mock.patch.object(server, "_core_json", _core({}, down=True)):
            self.assertEqual(server._credentials_entity(), "")
            self.assertFalse(server._credentials_invalid())
        with mock.patch.object(server, "_core_json", _core({RENAMED_ID: "off"})):
            self.assertEqual(server._credentials_entity(), RENAMED_ID)


if __name__ == "__main__":
    unittest.main()
