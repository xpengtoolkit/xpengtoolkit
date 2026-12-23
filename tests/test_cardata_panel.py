#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The XPENG Data sidebar panel survives a reload (issue #46).

Reported 2026-12-13 on 0.7.8: saving any integration option made the sidebar
entry disappear, and reloading the integration did not bring it back — only a
Core restart did. Two things combined:

* ``async_unload_entry`` removes the panel on every unload. Its comment says
  "config entry deleted, not a reload", but it cannot tell them apart: it
  excludes its own entry from the list of "remaining" entries, so a
  single-entry reload looks like "no enabled entries left".
* ``async_register_panel`` used to start with ``if hass.data.get(_DATA_KEY):
  return`` — a once-per-process guard. The state dict deliberately survives an
  unload (so the static paths are not registered twice), so the setup that
  follows a save returned immediately and never re-added the sidebar entry.

The fix is the ``panel_registered`` flag as the guard, which is what these tests
pin: enable -> remove (a reload) -> enable must register again, and the bundle's
static paths must still be registered exactly once.

    python3 tests/test_cardata_panel.py
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

_component.assert_is_default_target()
PANEL_PATH = _component.module_path("cardata_panel.py")


class _Hass:
    """Just the attributes the panel module touches."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.http = types.SimpleNamespace(async_register_static_paths=self._static)
        self.static_calls = 0

    async def _static(self, paths) -> None:
        self.static_calls += 1

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


PANEL_JS = PANEL_PATH.parent / "www" / "cardata-panel.js"


class BasemapTests(unittest.TestCase):
    """The map must not default to a tile server that blocks embedded apps."""

    def test_the_osm_tile_server_is_not_the_default(self):
        # Measured 2026-12-13: the route page showed "Access blocked - not
        # following tile usage policy" from tile.openstreetmap.org. Their policy
        # does not allow shipping it as an app's default tile source.
        source = PANEL_JS.read_text()
        self.assertNotIn("tile.openstreetmap.org", source)
        self.assertIn("server.arcgisonline.com", source)

    def test_the_basemap_carries_its_attribution(self):
        # A licence condition, not decoration: OSM data needs its credit, and
        # CARTO's basemap needs theirs.
        source = PANEL_JS.read_text()
        self.assertIn("openstreetmap.org/copyright", source)
        self.assertIn("esri.com", source)


class PanelLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.calls = {"register": 0, "remove": 0}
        calls = self.calls

        panel_custom = types.ModuleType("homeassistant.components.panel_custom")

        async def _register_panel(hass, **kwargs):
            calls["register"] += 1
            # Home Assistant raises when the URL path is already taken.
            if calls["register"] > 1 and not calls.get("removed_since"):
                raise ValueError("Overwriting panel xpeng-cardata")

        panel_custom.async_register_panel = _register_panel

        frontend = types.ModuleType("homeassistant.components.frontend")

        def _remove_panel(hass, url, warn_if_unknown=False):
            calls["remove"] += 1
            calls["removed_since"] = True

        frontend.async_remove_panel = _remove_panel

        http = types.ModuleType("homeassistant.components.http")
        http.StaticPathConfig = lambda *a, **k: object()

        components = types.ModuleType("homeassistant.components")
        components.__path__ = []
        self._modules = {
            "homeassistant": types.ModuleType("homeassistant"),
            "homeassistant.core": types.ModuleType("homeassistant.core"),
            "homeassistant.components": components,
            "homeassistant.components.panel_custom": panel_custom,
            "homeassistant.components.frontend": frontend,
            "homeassistant.components.http": http,
        }
        self._modules["homeassistant.core"].HomeAssistant = object
        self._patcher = mock.patch.dict(sys.modules, self._modules)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        # A fresh module per test: the state lives on hass.data, not the module,
        # but a fresh load keeps the tests independent of each other.
        spec = importlib.util.spec_from_file_location("cardata_panel_test", PANEL_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.panel = module

    async def _enable(self, hass):
        calls = self.calls
        calls["removed_since"] = False
        await self.panel.async_sync_panel(hass, True)

    async def test_enabling_twice_registers_once(self):
        hass = _Hass()
        await self._enable(hass)
        await self._enable(hass)
        self.assertEqual(self.calls["register"], 1)

    async def test_a_reload_puts_the_panel_back(self):
        """The reported sequence: unload removes it, setup must add it again."""
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_remove_panel(hass)   # what async_unload_entry does
        await self._enable(hass)                    # the setup that follows
        self.assertEqual(self.calls["remove"], 1)
        self.assertEqual(self.calls["register"], 2)
        self.assertTrue(hass.data[self.panel._DATA_KEY]["panel_registered"])

    async def test_the_bundle_is_served_once_across_a_reload(self):
        """Static paths must not be registered twice - HA refuses that."""
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_remove_panel(hass)
        await self._enable(hass)
        self.assertEqual(hass.static_calls, 1)

    async def test_disabling_removes_without_registering(self):
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_sync_panel(hass, False)
        self.assertEqual(self.calls["remove"], 1)
        self.assertEqual(self.calls["register"], 1)
        self.assertFalse(hass.data[self.panel._DATA_KEY]["panel_registered"])

    async def test_removing_twice_is_harmless(self):
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_remove_panel(hass)
        await self.panel.async_remove_panel(hass)
        self.assertEqual(self.calls["remove"], 1)


class ChargeCostPanelTests(unittest.TestCase):
    """Issue #58: the charge detail can save what the charge actually cost."""

    def test_the_charge_detail_has_a_cost_editor(self):
        source = PANEL_JS.read_text()
        self.assertIn("data-charge-cost", source)
        self.assertIn("data-save-cost", source)
        self.assertIn("data-clear-cost", source)
        self.assertIn("/charge_cost", source)

    def test_the_cost_endpoint_is_registered_in_the_api(self):
        api = (PANEL_PATH.parent / "cardata_api.py").read_text()
        self.assertIn('url = "/api/xpeng/cardata/charge_cost"', api)
        self.assertIn("CardataChargeCostView", api)


if __name__ == "__main__":
    unittest.main(verbosity=2)
