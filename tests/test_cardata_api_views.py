#!/usr/bin/env python3
"""Cardata HTTP view fixes: upload staging (#81) and lone track points (#82)."""
from __future__ import annotations

import importlib.util
import os
import pathlib
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()
VIN = "L1NNSGHA0SB000000"


class _HTTPException(Exception):
    def __init__(self, *args, reason="", **kwargs):
        super().__init__(reason or (args[0] if args else ""))
        self.reason = reason or (args[0] if args else "")


class _RequestEntityTooLarge(_HTTPException):
    def __init__(self, *, max_size=None, actual_size=None, **kwargs):
        super().__init__(reason="too large", **kwargs)
        self.max_size = max_size
        self.actual_size = actual_size


class _HTTPBadRequest(_HTTPException):
    pass


class _HTTPForbidden(_HTTPException):
    pass


class _HTTPServiceUnavailable(_HTTPException):
    pass


class _HTTPNotFound(_HTTPException):
    pass


class _Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status = status


def _json_response(data, status=200):
    return _Response(data, status)


class _HomeAssistantView:
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass


_STUBBED = (
    "aiohttp", "aiohttp.web", "homeassistant", "homeassistant.core",
    "homeassistant.components", "homeassistant.components.http",
    "custom_components", "custom_components.xpeng",
    "custom_components.xpeng.const",
    "custom_components.xpeng.cardata_store",
    "custom_components.xpeng.cardata_derive",
    "custom_components.xpeng.cardata_analytics",
    "custom_components.xpeng.cardata_importer",
    "custom_components.xpeng.cardata_api",
)


def _load_api():
    saved = {name: sys.modules.get(name) for name in _STUBBED}
    try:
        return _load_api_unrestored()
    finally:
        # Unittest discovery imports every test file in one process. Leaving a
        # fake aiohttp/homeassistant here would break the provider tests that
        # need the real module.
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def _load_api_unrestored():
    aiohttp = types.ModuleType("aiohttp")
    web = types.ModuleType("aiohttp.web")
    web.HTTPException = _HTTPException
    web.HTTPBadRequest = _HTTPBadRequest
    web.HTTPForbidden = _HTTPForbidden
    web.HTTPServiceUnavailable = _HTTPServiceUnavailable
    web.HTTPNotFound = _HTTPNotFound
    web.HTTPRequestEntityTooLarge = _RequestEntityTooLarge
    web.json_response = _json_response
    web.Response = _Response
    web.Request = object
    aiohttp.web = web
    sys.modules["aiohttp"] = aiohttp
    sys.modules["aiohttp.web"] = web

    ha = types.ModuleType("homeassistant")
    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    components = types.ModuleType("homeassistant.components")
    http = types.ModuleType("homeassistant.components.http")
    http.HomeAssistantView = _HomeAssistantView
    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.components"] = components
    sys.modules["homeassistant.components.http"] = http

    pkg = types.ModuleType("custom_components")
    pkg.__path__ = []
    xpkg = types.ModuleType("custom_components.xpeng")
    xpkg.__path__ = [str(PKG)]
    sys.modules["custom_components"] = pkg
    sys.modules["custom_components.xpeng"] = xpkg
    const = types.ModuleType("custom_components.xpeng.const")
    for name in (
        "CONF_CARDATA_CURRENCY", "CONF_CARDATA_ENABLED",
        "CONF_CARDATA_EVCONDUIT_ENABLED", "CONF_CARDATA_EVCONDUIT_KEY",
        "CONF_CARDATA_EVCONDUIT_URL", "CONF_CARDATA_GPS_DB",
        "CONF_CARDATA_GPS_DEVICE", "CONF_CARDATA_IMPORT_DIR",
        "CONF_CARDATA_RATE", "CONF_CARDATA_RETENTION_DAYS",
    ):
        setattr(const, name, name.lower())
    const.DOMAIN = "xpeng"
    sys.modules["custom_components.xpeng.const"] = const

    for name in ("cardata_store", "cardata_derive", "cardata_analytics"):
        spec = importlib.util.spec_from_file_location(
            f"custom_components.xpeng.{name}", PKG / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"custom_components.xpeng.{name}"] = mod
        spec.loader.exec_module(mod)
    # The upload view only needs the size limit from the importer.
    importer = types.ModuleType("custom_components.xpeng.cardata_importer")
    importer.MAX_UPLOAD_BYTES = 1024 * 1024
    sys.modules["custom_components.xpeng.cardata_importer"] = importer

    spec = importlib.util.spec_from_file_location(
        "custom_components.xpeng.cardata_api", PKG / "cardata_api.py"
    )
    api = importlib.util.module_from_spec(spec)
    sys.modules["custom_components.xpeng.cardata_api"] = api
    spec.loader.exec_module(api)
    return api, importer


api, importer_module = _load_api()
store = api.cardata_store


class FakeHass:
    def __init__(self, importer):
        self.data = {api.DOMAIN: {"entry": {"cardata_import": importer}}}
        self.config = types.SimpleNamespace(time_zone="Europe/Zurich")

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class FakePart:
    def __init__(self, name, filename, data):
        self.name = name
        self.filename = filename
        self._data = data

    async def read_chunk(self, size):
        chunk = self._data[:size]
        self._data = self._data[size:]
        return chunk


class FakeReader:
    def __init__(self, parts):
        self._parts = iter(parts)

    async def next(self):
        return next(self._parts, None)


class FakeRequest:
    def __init__(self, parts, *, admin=True):
        self._parts = parts
        self._user = types.SimpleNamespace(is_admin=admin)

    def get(self, key):
        return self._user if key == "hass_user" else None

    async def multipart(self):
        return FakeReader(self._parts)


class FakeImporter:
    def __init__(self, directory):
        self.directory = directory
        self.submitted = []

    def submit(self, path):
        self.submitted.append(path)


class UploadStagingTest(unittest.IsolatedAsyncioTestCase):
    """Issue #81: mode, cleanup and collision-safe publication."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.importer = FakeImporter(self.tmp.name)
        self.view = api.CardataImportView(FakeHass(self.importer))
        self.original_limit = api.MAX_UPLOAD_BYTES

    def tearDown(self):
        api.MAX_UPLOAD_BYTES = self.original_limit

    async def _upload(self, data, filename="export.zip", *, admin=True):
        return await self.view.post(
            FakeRequest([FakePart("file", filename, data)], admin=admin)
        )

    async def test_a_fresh_uploads_directory_is_private_and_the_upload_queues(self):
        result = await self._upload(b"zip-bytes")
        incoming = os.path.join(self.tmp.name, ".uploads")
        mode = stat.S_IMODE(os.stat(incoming).st_mode)
        self.assertEqual(mode, 0o700)
        self.assertEqual(result.status, 202)
        self.assertEqual(len(self.importer.submitted), 1)
        saved = self.importer.submitted[0]
        with open(saved, "rb") as handle:
            self.assertEqual(handle.read(), b"zip-bytes")
        self.assertEqual(os.listdir(incoming), [])

    async def test_an_existing_unusable_uploads_mode_is_repaired(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        incoming = os.path.join(self.tmp.name, ".uploads")
        os.makedirs(incoming, mode=0o700)
        os.chmod(incoming, 0o100)
        result = await self._upload(b"zip-bytes")
        self.assertEqual(result.status, 202)
        self.assertEqual(stat.S_IMODE(os.stat(incoming).st_mode), 0o700)

    async def test_two_uploads_in_one_second_do_not_overwrite(self):
        self.importer.submitted.clear()
        with mock.patch.object(api.time, "strftime", return_value="20260102-000000"):
            first = await self._upload(b"A", filename="same.zip")
            second = await self._upload(b"B", filename="same.zip")
        paths = self.importer.submitted
        self.assertEqual(len(paths), 2)
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual(os.path.basename(paths[0]), "same.zip")
        self.assertEqual(
            os.path.basename(paths[1]), "20260102-000000-same.zip"
        )
        with open(paths[0], "rb") as handle:
            self.assertEqual(handle.read(), b"A")
        with open(paths[1], "rb") as handle:
            self.assertEqual(handle.read(), b"B")
        self.assertEqual(first.data["file"], paths[0])
        self.assertEqual(second.data["file"], paths[1])

    async def test_an_oversized_upload_leaves_no_part_behind(self):
        api.MAX_UPLOAD_BYTES = 4
        incoming = os.path.join(self.tmp.name, ".uploads")
        with self.assertRaises(_RequestEntityTooLarge):
            await self._upload(b"12345")
        self.assertEqual(os.listdir(incoming), [])
        self.assertEqual(self.importer.submitted, [])

    async def test_a_non_zip_and_a_non_admin_are_rejected(self):
        with self.assertRaises(_HTTPBadRequest):
            await self._upload(b"data", filename="notzip.txt")
        with self.assertRaises(_HTTPForbidden):
            await self._upload(b"data", admin=False)
        self.assertEqual(self.importer.submitted, [])


class TripTrackDetailTest(unittest.TestCase):
    """Issue #82: one point is not a complete track, but keeps its position."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "track.db")
        with store.opened(self.path) as conn:
            conn.execute(
                "INSERT INTO trips(id,vin,started_at,ended_at,distance_km,origin) "
                "VALUES('trip:1',?,10,20,1.0,'live')", (VIN,)
            )
        self.recorder = types.SimpleNamespace(vin=VIN, store_path=self.path)

    def _detail(self, points):
        with store.opened(self.path) as conn:
            conn.execute("DELETE FROM trip_points WHERE trip_id='trip:1'")
            for ts, lat, lon in points:
                conn.execute(
                    "INSERT INTO trip_points(trip_id,ts,lat,lon) VALUES(?,?,?,?)",
                    ("trip:1", ts, lat, lon),
                )
        return api.CardataTripsView._detail(self.recorder, "trip:1")

    def test_zero_and_one_position_are_not_complete_tracks(self):
        zero = self._detail([])
        self.assertFalse(zero["track_complete"])
        self.assertEqual(zero["track"], [])
        one = self._detail([(10, 10.5, 20.5)])
        self.assertFalse(one["track_complete"])
        self.assertEqual(len(one["track"]), 1)
        self.assertEqual((one["track"][0]["lat"], one["track"][0]["lon"]),
                         (10.5, 20.5))
        two = self._detail([(10, 10.5, 20.5), (20, 11.5, 21.5)])
        self.assertTrue(two["track_complete"])
        self.assertEqual(len(two["track"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
