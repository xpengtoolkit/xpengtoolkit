"""Register the XPENG Data sidebar panel and its prebuilt bundle.

The panel is a plain web component (no build step on the Home Assistant host),
served from the integration and registered through ``panel_custom``. Like the
bundled vehicle card, the URL carries a content hash so a new version is fetched
instead of a cached one - a stale panel that silently renders yesterday's schema
is the failure this prevents.
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

PANEL_URL = "xpeng-cardata"
PANEL_COMPONENT = "xpeng-cardata-panel"
PANEL_TITLE = "XPENG Data"
PANEL_ICON = "mdi:chart-timeline-variant"
JS_PATH = Path(__file__).parent / "www" / "cardata-panel.js"
JS_URL = "/xpeng/cardata-panel.js"
LEAFLET_DIR = Path(__file__).parent / "www" / "vendor" / "leaflet-1.9.4"
LEAFLET_JS_URL = "/xpeng/vendor/leaflet/leaflet.js"
LEAFLET_CSS_URL = "/xpeng/vendor/leaflet/leaflet.css"
_DATA_KEY = "xpeng_cardata_panel"


def _module_url() -> str:
    digest = hashlib.sha256(JS_PATH.read_bytes()).hexdigest()[:12]
    return f"{JS_URL}?v={digest}"


async def async_register_panel(hass: HomeAssistant) -> None:
    """Serve the bundle and add the sidebar entry.

    Re-entrant on purpose. ``async_unload_entry`` removes the panel on a reload
    as well as on a deletion (it cannot tell them apart), and a reload is
    followed by setup again - so "register once per process" left the sidebar
    entry gone until the next Home Assistant restart (issue #46, 2026-12-13).
    The guard is the ``panel_registered`` flag, not the presence of the state
    dict, which deliberately survives an unload so the static paths are not
    registered twice.
    """
    if (hass.data.get(_DATA_KEY) or {}).get("panel_registered"):
        return
    if not JS_PATH.is_file():
        _LOGGER.error("XPENG Data panel bundle missing at %s", JS_PATH)
        return
    try:
        from homeassistant.components import panel_custom
        from homeassistant.components.http import StaticPathConfig
    except ImportError:  # pragma: no cover - frontend always ships with HA
        return

    state: dict[str, Any] = hass.data.setdefault(_DATA_KEY, {})
    if not state.get("static_registered"):
        paths = [StaticPathConfig(JS_URL, str(JS_PATH), False)]
        if (LEAFLET_DIR / "leaflet.js").is_file():
            paths.extend([
                StaticPathConfig(LEAFLET_JS_URL, str(LEAFLET_DIR / "leaflet.js"), False),
                StaticPathConfig(LEAFLET_CSS_URL, str(LEAFLET_DIR / "leaflet.css"), False),
            ])
        await hass.http.async_register_static_paths(paths)
        state["static_registered"] = True

    if not state.get("panel_registered"):
        # Hashing the bundle reads a file: keep it off the event loop, the same
        # way the vehicle card does for its own cache-busting URL.
        module_url = await hass.async_add_executor_job(_module_url)
        try:
            await panel_custom.async_register_panel(
                hass,
                frontend_url_path=PANEL_URL,
                webcomponent_name=PANEL_COMPONENT,
                sidebar_title=PANEL_TITLE,
                sidebar_icon=PANEL_ICON,
                module_url=module_url,
                config={},
                require_admin=False,
                embed_iframe=False,
            )
            state["panel_registered"] = True
            _LOGGER.info("XPENG Data panel registered")
        except ValueError:
            # Already registered (a reload), or a path collision. Either way the
            # panel's module URL is unchanged for this process.
            state["panel_registered"] = True
        except Exception:  # noqa: BLE001 - the car must work without its panel
            _LOGGER.exception("Unable to register the XPENG Data panel")


async def async_sync_panel(hass: HomeAssistant, enabled: bool) -> None:
    """Show the sidebar entry exactly while local recording is enabled."""
    if enabled:
        await async_register_panel(hass)
    else:
        await async_remove_panel(hass)


async def async_remove_panel(hass: HomeAssistant) -> None:
    """Remove the sidebar entry (config entry deleted, not a reload)."""
    state = hass.data.get(_DATA_KEY) or {}
    if not state.get("panel_registered"):
        return
    try:
        from homeassistant.components import frontend

        frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
        _LOGGER.info("XPENG Data panel removed")
    except Exception:  # noqa: BLE001
        _LOGGER.debug("could not remove the XPENG Data panel", exc_info=True)
    state["panel_registered"] = False
