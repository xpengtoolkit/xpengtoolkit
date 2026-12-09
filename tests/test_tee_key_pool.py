#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the TEE key-pool parser and the OQS bootstrap guard.

    python3 tests/test_tee_key_pool.py
    python3 -m unittest discover -s tests -v

Two independent implementations of XPENG's client stack now exist: this one, and
the Java iOS impersonation in `sbonnell/xpeng-direct` (reverse-engineered locally
into /Volumes/projects/xpengdirect). Its decompiled `ProtocolCrypto` settled two
questions this module pins:

* the bootstrap key set has **two** serialisations and no fixed size — the native
  client takes 1-256 keys, strips tabs before parsing, and requires 16-byte
  AES-128 keys. This client required exactly ten keys in one serialisation, so a
  wider pool surfaced as "expected 10 keys in secreteKey plaintext", which reads
  like a parse bug rather than a server change.
* a response carrying `ct` instead of `secreteKey` is the post-quantum (OQS)
  bootstrap, which the native client refuses outright. Failing on it by name is
  better than a KeyError or an "empty key set" further down.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
# Load the stdlib module before the component directory can shadow it.
import calendar  # noqa: F401
import json
import pathlib
# Cache the stdlib extension before component select.py can shadow it.
import select  # noqa: F401
import sys
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

API_PATH = _component.module_path("xpeng_api.py")


def _stub_cryptography() -> None:
    """Stand in for `cryptography` when it is absent, as the API imports it."""
    try:
        import cryptography  # noqa: F401
        return
    except ImportError:
        pass

    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    class _Any(types.ModuleType):
        def __getattr__(self, name):
            child = _Any(f"{self.__name__}.{name}")
            setattr(self, name, child)
            return child

    def fake_import(name, *args, **kwargs):
        if name == "cryptography" or name.startswith("cryptography."):
            return _Any(name)
        return real_import(name, *args, **kwargs)

    if isinstance(__builtins__, dict):
        __builtins__["__import__"] = fake_import
    else:
        __builtins__.__import__ = fake_import


def _load_api():
    api_dir = str(API_PATH.parent)
    if api_dir not in sys.path:
        sys.path.insert(0, api_dir)
    spec = importlib.util.spec_from_file_location("xpeng_api_keypool_under_test", API_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_stub_cryptography()

try:  # the end-to-end cases need the real cipher
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    HAVE_CRYPTO = True
except ImportError:  # pragma: no cover - depends on the interpreter
    HAVE_CRYPTO = False

api = _load_api()


def _key(marker: int, length: int = 16) -> bytes:
    return bytes([marker]) * length


def _legacy_payload(count: int, length: int = 16) -> str:
    """The `{0:{...},1:{...}}` form, not valid JSON."""
    entries = ",".join(
        f'{i}:{{"index":{i},"key":"{base64.b64encode(_key(i, length)).decode()}"}}'
        for i in range(count)
    )
    return "{" + entries + "}"


def _foundation_payload(keys: list[bytes]) -> str:
    """The `{"0":"{\\"index\\":0,\\"key\\":\\"...\\"}"}` form."""
    return json.dumps(
        {
            str(i): json.dumps({"index": i, "key": base64.b64encode(key).decode()})
            for i, key in enumerate(keys)
        }
    )


def _encrypt(payload: str, device_id: str) -> str:
    """AES-ECB/PKCS5 under MD5(deviceId), the way the server wraps it."""
    raw = payload.encode("utf-8")
    padding = 16 - len(raw) % 16
    padded = raw + bytes([padding]) * padding
    key = hashlib.md5(device_id.encode("utf-8")).digest()
    encryptor = Cipher(algorithms.AES(key), modes.ECB(), backend=default_backend()).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


class TestLegacyIndexed(unittest.TestCase):
    def test_the_ten_key_form_still_parses(self):
        """The only shape this client used to accept, and what it receives today."""
        keys, key_format = api.parse_provisioned_keys(_legacy_payload(10))
        self.assertEqual(len(keys), 10)
        self.assertEqual(key_format, "legacy-indexed")
        self.assertEqual(keys[0], _key(0))
        self.assertEqual(keys[9], _key(9))

    def test_a_wider_key_set_is_accepted(self):
        """The native client takes 1-256 keys; requiring ten turned 12 into a bug.

        The old parser raised `expected 10 keys in secreteKey plaintext, got 12`
        — a message that blames the payload for what is a client assumption.
        """
        keys, _ = api.parse_provisioned_keys(_legacy_payload(12))
        self.assertEqual(len(keys), 12)

    def test_a_single_key_is_enough(self):
        keys, _ = api.parse_provisioned_keys(_legacy_payload(1))
        self.assertEqual(len(keys), 1)

    def test_tabs_are_stripped_before_parsing(self):
        """The native client does `replace("\\t", "")` before parsing."""
        indented = _legacy_payload(10).replace(",", ",\t")
        keys, _ = api.parse_provisioned_keys(indented)
        self.assertEqual(len(keys), 10)

    def test_entries_are_ordered_by_their_index(self):
        """The auth envelope addresses a key by position, so order is the contract."""
        entries = [(0, 0), (2, 2), (1, 1)]

        def entry(index: int, marker: int) -> str:
            encoded = base64.b64encode(_key(marker)).decode()
            return f'{index}:{{"index":{index},"key":"{encoded}"}}'

        payload = "{" + ",".join(entry(i, m) for i, m in entries) + "}"
        keys, _ = api.parse_provisioned_keys(payload)
        self.assertEqual(keys, [_key(0), _key(1), _key(2)])


class TestFoundationDictionary(unittest.TestCase):
    def test_the_json_map_form_parses(self):
        keys, key_format = api.parse_provisioned_keys(
            _foundation_payload([_key(7), _key(8), _key(9)])
        )
        self.assertEqual(key_format, "foundation-dictionary")
        self.assertEqual(keys, [_key(7), _key(8), _key(9)])


class TestKeyMaterial(unittest.TestCase):
    def test_a_32_byte_key_is_accepted(self):
        """The native client only ships AES-128 today, but AES-256 is one byte away."""
        keys, _ = api.parse_provisioned_keys(_legacy_payload(2, length=32))
        self.assertEqual([len(k) for k in keys], [32, 32])

    def test_a_17_byte_key_names_its_length(self):
        with self.assertRaises(ValueError) as ctx:
            api.parse_provisioned_keys(_legacy_payload(1, length=17))
        self.assertIn("17 bytes", str(ctx.exception))

    def test_an_empty_payload_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            api.parse_provisioned_keys("   ")
        self.assertIn("empty", str(ctx.exception))

    def test_a_garbage_payload_is_rejected(self):
        with self.assertRaises(ValueError):
            api.parse_provisioned_keys("this is not a key set")

    def test_more_than_256_keys_is_rejected(self):
        """One byte of key index, so 256 is the protocol ceiling."""
        keys = [_key(i % 250) for i in range(257)]
        with self.assertRaises(ValueError) as ctx:
            api.parse_provisioned_keys(_foundation_payload(keys))
        self.assertIn("257", str(ctx.exception))


@unittest.skipUnless(HAVE_CRYPTO, "cryptography is not installed")
class TestDecryptSecreteKey(unittest.TestCase):
    def test_a_wrapped_legacy_set_round_trips(self):
        device_id = "678C86F6-55B5-408E-A4E8-390451E511DE"
        pool = api.decrypt_secrete_key(_encrypt(_legacy_payload(10), device_id), device_id)
        self.assertEqual(sorted(pool), list(range(10)))
        self.assertEqual(pool[0], _key(0))
        self.assertEqual(pool[9], _key(9))

    def test_a_wrong_device_id_is_named(self):
        """The wrapping key is MD5(deviceId), so a mismatch is unreadable bytes."""
        blob = _encrypt(_legacy_payload(10), "device-a")
        with self.assertRaises(ValueError) as ctx:
            api.decrypt_secrete_key(blob, "device-b")
        self.assertIn("device id", str(ctx.exception))

    def test_ciphertext_not_block_aligned_is_named(self):
        with self.assertRaises(ValueError) as ctx:
            api.decrypt_secrete_key(
                base64.b64encode(b"short").decode("ascii"), "device-a"
            )
        self.assertIn("block", str(ctx.exception))

    def test_ciphertext_that_is_not_base64_is_named(self):
        with self.assertRaises(ValueError) as ctx:
            api.decrypt_secrete_key("a", "device-a")
        self.assertIn("base64", str(ctx.exception))


class TestOqsGuard(unittest.TestCase):
    """A `ct` response is the post-quantum bootstrap, refused by name."""

    def setUp(self):
        self._real_headers = api.build_tenant_headers
        self._real_send = api._send_api_request
        api.build_tenant_headers = lambda *a, **k: ({}, {"deviceId": "dev-1"})

    def tearDown(self):
        api.build_tenant_headers = self._real_headers
        api._send_api_request = self._real_send

    def _respond(self, data):
        api._send_api_request = lambda *a, **k: {
            "status": 200,
            "body": json.dumps({"code": 200, "data": data}),
        }

    def test_the_post_quantum_bootstrap_is_named(self):
        self._respond({"teeId": "a" * 64, "ct": "ciphertext"})
        with self.assertRaises(ValueError) as ctx:
            api.fetch_tenant(None)
        message = str(ctx.exception)
        self.assertIn("OQS", message)
        self.assertIn("post-quantum", message)

    def test_a_missing_key_set_names_what_arrived(self):
        self._respond({"teeId": "a" * 64, "unexpected": 1})
        with self.assertRaises(ValueError) as ctx:
            api.fetch_tenant(None)
        self.assertIn("teeId", str(ctx.exception))
        self.assertIn("unexpected", str(ctx.exception))

    @unittest.skipUnless(HAVE_CRYPTO, "cryptography is not installed")
    def test_a_normal_response_still_builds_a_tenant(self):
        """The guard must not reject the working shape."""
        self._respond(
            {
                "teeId": "a" * 64,
                "secreteKey": _encrypt(_legacy_payload(10), "dev-1"),
                "version": 2,
            }
        )
        tenant = api.fetch_tenant(None)
        self.assertEqual(tenant["teeId"], "a" * 64)
        self.assertEqual(len(tenant["_key_pool"]), 10)
        self.assertEqual(
            base64.b64decode(tenant["keys"]["0"]), _key(0)
        )


class TestLastResortShim(unittest.TestCase):
    def test_the_by_path_fallback_reads_the_real_code_set(self):
        """The old shim kept its own copy of the codes and drifted once.

        Load the API with the component directory off `sys.path` and no
        `xpeng_errors` in `sys.modules`: the module must still classify a code
        the hand-kept copy never knew (12010206, session-expired class).
        """
        saved_path = list(sys.path)
        saved_module = sys.modules.pop("xpeng_errors", None)
        sys.path[:] = [p for p in sys.path if p != str(API_PATH.parent)]
        try:
            spec = importlib.util.spec_from_file_location(
                "xpeng_api_shim_under_test", API_PATH
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path[:] = saved_path
            if saved_module is not None:
                sys.modules["xpeng_errors"] = saved_module

        self.assertTrue(module.is_token_expired_response({"code": 12010206}))
        self.assertTrue(module.is_token_expired_response({"code": 12010106}))
        self.assertFalse(module.is_token_expired_response({"code": 12051102}))


if __name__ == "__main__":
    unittest.main()
