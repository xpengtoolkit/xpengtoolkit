#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""An ordinary MQTT drop is not a credential failure, and a first connect retries.

Measured on a live install (0.6.56), 2026-12-07 .. 2026-12-10:

* ``binary_sensor.<car>_credentials_valid`` went OFF for 30-150 s on every
  ``Keep alive timeout`` / network drop and came back ON once paho reconnected -
  13 times in one evening. Nothing was refused: with mint-on-demand nothing is
  minted while a session is live, so ``last_success_at`` was minutes old and the
  moment ``connected`` turned False the 3 x 45 s staleness bound reported
  "no successful refresh". Automations watching the sensor fired a
  "credentials restored" notice after every blip.
* After a Home Assistant restart before DNS was up, ``connect()`` raised
  ``[Errno -3] Try again`` before ``loop_start()`` ran, so paho never retried and
  the car stayed disconnected until the silence watchdog's next pass, 30 min later.

The fixes pinned here:

1. the broker accepting the credential (CONNACK success), and a live session ending
   without a refusal, call the session-ok callback - the same evidence a mint is;
2. ``connect()`` uses ``connect_async`` + ``loop_start``, so paho's
   ``loop_forever(retry_first_connection=True)`` retries the first connect.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

MODULE_PATH = _component.module_path("mqtt_client.py")


def _stub_paho() -> None:
    try:
        import paho.mqtt.client  # noqa: F401

        return
    except ImportError:
        pass

    class _Any(types.ModuleType):
        def __getattr__(self, name):
            child = _Any(f"{self.__name__}.{name}")
            setattr(self, name, child)
            return child

    paho = _Any("paho")
    mqtt = _Any("paho.mqtt")
    client = _Any("paho.mqtt.client")
    mqtt.client = client
    paho.mqtt = mqtt
    sys.modules.setdefault("paho", paho)
    sys.modules.setdefault("paho.mqtt", mqtt)
    sys.modules.setdefault("paho.mqtt.client", client)


_stub_paho()
_spec = importlib.util.spec_from_file_location("mqtt_client_session_ok", MODULE_PATH)
assert _spec and _spec.loader
mqtt_client = importlib.util.module_from_spec(_spec)
sys.modules["mqtt_client_session_ok"] = mqtt_client
_spec.loader.exec_module(mqtt_client)


class _FakePaho:
    def __init__(self):
        self.subscribed: list[str] = []
        self.credentials: list[tuple[str, str]] = []

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)
        return (0, len(self.subscribed))

    def username_pw_set(self, username, password=None):
        self.credentials.append((username, password))


def _client():
    c = mqtt_client.XPengMQTTClient(
        client_id="xmart:app:10225403:4dc51b29c3dee8b8ea6f7648ce407ffa",
        password="P1",
        server="iot-app-global.xiaopeng.com:8885",
        user_id="10225403",
    )
    c._client = _FakePaho()
    return c


class TestSessionOk(unittest.TestCase):
    def setUp(self):
        self.client = _client()
        self.calls = 0

        def _cb():
            self.calls += 1

        self.client.set_session_ok_callback(_cb)

    def test_connack_success_counts_as_success(self):
        self.client._on_connect(self.client._client, None, {}, 0)
        self.assertTrue(self.client._connected)
        self.assertEqual(self.calls, 1)

    def test_a_live_session_dropping_counts_as_success(self):
        self.client._on_connect(self.client._client, None, {}, 0)
        self.client._on_disconnect(
            self.client._client, None, None, "Keep alive timeout"
        )
        self.assertFalse(self.client._connected)
        # One for the CONNACK, one for the session that ended unrefused.
        self.assertEqual(self.calls, 2)

    def test_a_disconnect_without_a_session_is_not_success(self):
        """A failed attempt (never connected) must not stamp anything."""
        self.client._on_disconnect(
            self.client._client, None, None, "Unspecified error"
        )
        self.assertEqual(self.calls, 0)

    def test_a_refused_connect_is_not_success(self):
        self.client._on_connect(self.client._client, None, {}, 5)
        self.assertEqual(self.calls, 0)

    def test_a_raising_callback_never_breaks_the_client(self):
        def _boom():
            raise RuntimeError("diagnostic broke")

        self.client.set_session_ok_callback(_boom)
        self.client._on_connect(self.client._client, None, {}, 0)
        self.assertTrue(self.client._connected)

    def test_no_callback_is_fine(self):
        self.client.set_session_ok_callback(None)
        self.client._on_connect(self.client._client, None, {}, 0)
        self.client._on_disconnect(self.client._client, None, None, "x")


class TestFirstConnectRetries(unittest.TestCase):
    def test_connect_uses_connect_async(self):
        """A synchronous connect() raises before loop_start() and paho never retries."""
        source = MODULE_PATH.read_text(encoding="utf-8")
        body = source[source.index("    def connect(self) -> None:"):]
        body = body[: body.index("\n    def ", 10)]
        self.assertIn("client.connect_async(", body)
        self.assertNotIn("client.connect(host", body)
        self.assertLess(
            body.index("client.connect_async("), body.index("client.loop_start()")
        )


class TestWiring(unittest.TestCase):
    def test_setup_entry_records_session_ok_as_credential_success(self):
        source = (MODULE_PATH.parent / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("mqtt_client.set_session_ok_callback(", source)
        self.assertIn(
            "call_soon_threadsafe(_record_credential_success, refresh_state)", source
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
