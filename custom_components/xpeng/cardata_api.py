"""HTTP views behind the XPENG Data panel.

Each view is a thin reader: resolve this entry's recorder, read its SQLite file
on the executor, and hand the rows to ``cardata_analytics``. No arithmetic and
no caching here, so what the panel shows is exactly what the store holds.

All views require a Home Assistant session (``requires_auth``); there is no
token of their own to leak, and the frontend calls them with the session it
already has.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from . import cardata_analytics as analytics
from . import cardata_derive, cardata_store
from .cardata_importer import MAX_UPLOAD_BYTES
from .const import (
    CONF_CARDATA_CURRENCY,
    CONF_CARDATA_ENABLED,
    CONF_CARDATA_EVCONDUIT_ENABLED,
    CONF_CARDATA_EVCONDUIT_KEY,
    CONF_CARDATA_EVCONDUIT_URL,
    CONF_CARDATA_GPS_DB,
    CONF_CARDATA_GPS_DEVICE,
    CONF_CARDATA_IMPORT_DIR,
    CONF_CARDATA_RATE,
    CONF_CARDATA_RETENTION_DAYS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "cardata"
MAX_DAYS = 3650


def importer_for(hass: HomeAssistant) -> Any | None:
    """The first entry's ZIP importer, or None when recording is off."""
    for data in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(data, dict) and data.get("cardata_import") is not None:
            return data["cardata_import"]
    return None


def recorder_for(hass: HomeAssistant) -> Any | None:
    """The first enabled recorder, or None.

    One integration entry is the normal case; a second car has its own entry and
    the panel asks for the first. The API is intentionally single-vehicle until
    the panel has a vehicle switch, rather than pretending to aggregate two
    cars into numbers that describe neither.
    """
    for data in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(data, dict) and data.get(DATA_KEY) is not None:
            return data[DATA_KEY]
    return None


def _days(request: web.Request, default: int = 30) -> int:
    try:
        value = int(request.query.get("days", default))
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, MAX_DAYS))


_UPLOAD_PUBLISH_LOCK = threading.Lock()
_UPLOAD_ABANDONED_AGE_SECONDS = 24 * 3600


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _open_private_upload(path: str):
    """Create a private, exclusively-owned temporary upload file."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    return os.fdopen(fd, "wb")


def _ensure_private_uploads_dir(incoming: str) -> None:
    """Create .uploads with an explicit mode, repairing an unusable old one.

    ``os.makedirs(path, 0o700, exist_ok=True)`` does not weaken an existing
    directory. A directory left as mode 0001 by the old positional-bool bug
    (issue #81) is genuinely unusable, though, so give the owner access back -
    and only then.
    """
    os.makedirs(incoming, mode=0o700, exist_ok=True)
    if not os.access(incoming, os.R_OK | os.W_OK | os.X_OK):
        os.chmod(incoming, 0o700)


def _cleanup_abandoned_uploads(incoming: str) -> None:
    """Remove old .part/.claim leftovers from an interrupted upload (issue #81)."""
    try:
        names = os.listdir(incoming)
    except OSError:
        return
    cutoff = time.time() - _UPLOAD_ABANDONED_AGE_SECONDS
    for name in names:
        if not (name.endswith(".part") or name.endswith(".claim")):
            continue
        path = os.path.join(incoming, name)
        try:
            if os.path.getmtime(path) <= cutoff:
                os.unlink(path)
        except OSError:
            pass


def _publish_upload(
    temp: str, directory: str, incoming: str, filename: str
) -> str:
    """Atomically publish an upload under a name no other upload can claim.

    Issue #81: two uploads with the same basename inside one second must not
    overwrite each other. The final name is claimed with an exclusive marker
    under ``.uploads`` (not in the watched folder), so the watcher never sees a
    half-written target and concurrent processes cannot choose the same name.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with _UPLOAD_PUBLISH_LOCK:
        for attempt in range(10000):
            if attempt == 0:
                candidate = os.path.join(directory, filename)
            elif attempt == 1:
                candidate = os.path.join(directory, f"{stamp}-{filename}")
            else:
                candidate = os.path.join(
                    directory, f"{stamp}-{attempt - 1}-{filename}"
                )
            claim = os.path.join(
                incoming,
                hashlib.sha256(
                    os.path.basename(candidate).encode("utf-8")
                ).hexdigest()
                + ".claim",
            )
            try:
                fd = os.open(
                    claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
            except FileExistsError:
                continue
            try:
                if os.path.exists(candidate):
                    continue
                os.replace(temp, candidate)
                # Durability for the rename before the file is queued.
                try:
                    dirfd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(dirfd)
                    finally:
                        os.close(dirfd)
                except OSError:
                    pass
                return candidate
            finally:
                os.close(fd)
                _unlink_quiet(claim)
    raise OSError("could not allocate a unique upload filename")


class _CardataView(HomeAssistantView):
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    def _recorder(self, request: web.Request):
        recorder = recorder_for(self.hass)
        if recorder is None:
            raise web.HTTPServiceUnavailable(reason="Local recording is not enabled")
        return recorder

    async def _read(self, fn, *args):
        try:
            return await self.hass.async_add_executor_job(fn, *args)
        except cardata_store.StoreUnavailableError as err:
            raise web.HTTPServiceUnavailable(reason=str(err)) from err
        except sqlite3.OperationalError as err:
            if "locked" in str(err).lower() or "busy" in str(err).lower():
                raise web.HTTPServiceUnavailable(
                    reason="Cardata database is busy; try again shortly"
                ) from err
            raise

    def _range(self, recorder, days: int) -> tuple[str, str, str, str]:
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        return first, last, *analytics.epoch_bounds(first, last, recorder.tz)


class CardataOverviewView(_CardataView):
    url = "/api/xpeng/cardata/overview"
    name = "api:xpeng:cardata:overview"

    async def get(self, request: web.Request) -> web.Response:
        recorder = self._recorder(request)
        days = _days(request, 30)
        payload = await self._read(self._overview, recorder, days)
        return web.json_response(payload)

    @staticmethod
    def _overview(recorder, days: int) -> dict[str, Any]:
        first, last, start, end = CardataOverviewView._bounds(recorder, days)
        with cardata_store.opened_read(recorder.store_path) as conn:
            daily = cardata_store.daily_between(conn, recorder.vin, first, last)
            trips = cardata_store.trips_between(conn, recorder.vin, start, end)
            charges = cardata_store.charges_between(conn, recorder.vin, start, end)
            totals = cardata_store.totals(conn, recorder.vin)
            last_sample = cardata_store.last_sample(conn, recorder.vin)
        return analytics.overview(
            vin=recorder.vin,
            name=recorder.name,
            daily=daily,
            trips=trips,
            charges=charges,
            totals=totals,
            rate=recorder.rate,
            currency=recorder.currency,
            first_day=first,
            last_day=last,
            usable_kwh=recorder.capacity_kwh,
            last_sample=last_sample,
            now=datetime.now(tz=recorder.tz),
            tz=recorder.tz,
        )

    @staticmethod
    def _bounds(recorder, days: int):
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        start, end = analytics.epoch_bounds(first, last, recorder.tz)
        return first, last, start, end


class CardataTripsView(_CardataView):
    url = "/api/xpeng/cardata/trips"
    name = "api:xpeng:cardata:trips"

    async def get(self, request: web.Request) -> web.Response:
        recorder = self._recorder(request)
        trip_id = request.query.get("id", "").strip()
        days = _days(request, 90)
        if trip_id:
            payload = await self._read(self._detail, recorder, trip_id)
            if payload is None:
                raise web.HTTPNotFound(reason="Unknown trip")
            return web.json_response(payload)
        payload = await self._read(self._list, recorder, days)
        return web.json_response(payload)

    @staticmethod
    def _window(recorder, days: int):
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        return first, last, *analytics.epoch_bounds(first, last, recorder.tz)

    @classmethod
    def _list(cls, recorder, days: int) -> dict[str, Any]:
        first, last, start, end = cls._window(recorder, days)
        with cardata_store.opened_read(recorder.store_path) as conn:
            trips = cardata_store.trips_between(conn, recorder.vin, start, end)
        cards = [analytics.trip_card(trip) for trip in trips]
        distance = sum(card["distance_km"] for card in cards if card["distance_km"])
        energy = sum(card["energy_kwh"] for card in cards if card["energy_kwh"] is not None)
        return {
            "period": {"from": first, "to": last, "days": days},
            "trips": cards,
            "totals": {
                "trips": len(cards),
                "distance_km": round(distance, 1),
                "energy_kwh": round(energy, 2),
                "consumption_kwh_100km": analytics.consumption(trips),
            },
            "currency": recorder.currency,
        }

    @staticmethod
    def _detail(recorder, trip_id: str) -> dict[str, Any] | None:
        with cardata_store.opened_read(recorder.store_path) as conn:
            trip = cardata_store.trip(conn, recorder.vin, trip_id)
            if trip is None:
                return None
            points = cardata_store.trip_points(conn, trip_id)
        card = analytics.trip_card(trip)
        card["track"] = [
            {
                "ts": point["ts"],
                "lat": point["lat"],
                "lon": point["lon"],
                "speed_kmh": point["speed_kmh"],
                "soc": point["soc"],
            }
            for point in points
            if point["lat"] is not None and point["lon"] is not None
        ]
        # Issue #82: one point is a position, not a route. The panel needs two
        # points to draw a track; the coordinate is still returned as a marker.
        card["track_complete"] = len(card["track"]) >= 2
        return card


class CardataChargingView(_CardataView):
    url = "/api/xpeng/cardata/charging"
    name = "api:xpeng:cardata:charging"

    async def get(self, request: web.Request) -> web.Response:
        recorder = self._recorder(request)
        charge_id = request.query.get("id", "").strip()
        days = _days(request, 90)
        if charge_id:
            payload = await self._read(self._detail, recorder, charge_id)
            if payload is None:
                raise web.HTTPNotFound(reason="Unknown charge")
            return web.json_response(payload)
        return web.json_response(await self._read(self._list, recorder, days))

    @staticmethod
    def _window(recorder, days: int):
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        return first, last, *analytics.epoch_bounds(first, last, recorder.tz)

    @classmethod
    def _list(cls, recorder, days: int) -> dict[str, Any]:
        first, last, start, end = cls._window(recorder, days)
        with cardata_store.opened_read(recorder.store_path) as conn:
            charges = cardata_store.charges_between(conn, recorder.vin, start, end)
        cards = [analytics.charge_card(charge, recorder.rate, recorder.currency) for charge in charges]
        energy = sum(card["energy_kwh"] for card in cards)
        ac = sum(1 for card in cards if not card["is_dc"])
        cost = analytics.cost_summary(charges, recorder.rate, recorder.currency)
        return {
            "period": {"from": first, "to": last, "days": days},
            "charges": cards,
            "totals": {
                "charges": len(cards),
                "ac": ac,
                "dc": len(cards) - ac,
                "energy_kwh": round(energy, 2),
                "cost": cost["total"],
                "cost_by_currency": cost["by_currency"],
                "cost_mixed": cost["mixed"],
                "cost_complete": cost["complete"],
                "cost_unpriced": cost["unpriced"],
                "cost_saved": cost["saved"],
                "cost_estimated": cost["estimated"],
                "cost_estimated_kwh": cost["estimated_kwh"],
            },
            "currency": cost["currency"] or recorder.currency,
            "rate": recorder.rate,
        }

    @staticmethod
    def _detail(recorder, charge_id: str) -> dict[str, Any] | None:
        with cardata_store.opened_read(recorder.store_path) as conn:
            charge = cardata_store.charge(conn, recorder.vin, charge_id)
            if charge is None:
                return None
            points = cardata_store.charge_points(conn, charge_id)
        card = analytics.charge_card(charge, recorder.rate, recorder.currency)
        card["curve"] = [
            {"ts": point["ts"], "power_kw": point["power_kw"], "soc": point["soc"]}
            for point in points
        ]
        return card


class CardataChargeCostView(_CardataView):
    """Save (or clear) what one charge actually cost (issue #58).

    The household rate in the settings prices every charge the same; a public
    or free charger did not. The total goes in the charge row's ``cost`` column
    (``currency`` too), which the live rebuild preserves by charge id. Clearing
    it - an empty or null ``cost`` - returns the charge to the configured rate.
    Admin-only, like the settings it stands beside.
    """

    url = "/api/xpeng/cardata/charge_cost"
    name = "api:xpeng:cardata:charge_cost"

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not getattr(user, "is_admin", False):
            raise web.HTTPForbidden(reason="Administrator only")
        recorder = self._recorder(request)
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(reason="Expected a JSON body") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(reason="Expected a JSON object")
        charge_id = str(body.get("id") or "").strip()
        if not charge_id:
            raise web.HTTPBadRequest(reason="id is required")
        raw = body.get("cost")
        cost: float | None
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            cost = None
        elif isinstance(raw, bool):
            raise web.HTTPBadRequest(reason="cost must be a number")
        else:
            try:
                cost = float(raw)
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(reason="cost must be a number") from None
            if not math.isfinite(cost) or cost < 0 or cost > 100000:
                raise web.HTTPBadRequest(reason="cost must be between 0 and 100000")
            cost = round(cost, 2)

        def apply() -> dict[str, Any] | None:
            with cardata_store.opened(recorder.store_path) as conn:
                if cardata_store.charge(conn, recorder.vin, charge_id) is None:
                    return None
                cardata_store.set_charge_cost(
                    conn, recorder.vin, charge_id, cost,
                    recorder.currency if cost is not None else None,
                )
                charge = cardata_store.charge(conn, recorder.vin, charge_id)
            return analytics.charge_card(charge, recorder.rate, recorder.currency)

        card = await self._read(apply)
        if card is None:
            raise web.HTTPNotFound(reason="Unknown charge")
        return web.json_response(card)


class CardataBatteryView(_CardataView):
    url = "/api/xpeng/cardata/battery"
    name = "api:xpeng:cardata:battery"

    async def get(self, request: web.Request) -> web.Response:
        recorder = self._recorder(request)
        days = _days(request, 90)
        return web.json_response(await self._read(self._battery, recorder, days))

    @staticmethod
    def _battery(recorder, days: int) -> dict[str, Any]:
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        start, end = analytics.epoch_bounds(first, last, recorder.tz)
        with cardata_store.opened_read(recorder.store_path) as conn:
            daily = cardata_store.daily_between(conn, recorder.vin, first, last)
            charges = cardata_store.charges_between(conn, recorder.vin, start, end)
            last_sample = cardata_store.last_sample(conn, recorder.vin)
            latest_status = cardata_store.latest_export_sample(
                conn, recorder.vin, "status"
            )
        payload = analytics.battery_health(
            daily=daily,
            charges=charges,
            live=analytics.live_state(last_sample),
            usable_kwh=recorder.capacity_kwh,
            first_day=first,
            last_day=last,
        )
        payload["charges_recent"] = [
            analytics.charge_card(charge, recorder.rate, recorder.currency)
            for charge in charges[:10]
        ]
        capacities = [
            charge["implied_pack_kwh"]
            for charge in charges
            if charge.get("implied_pack_kwh") is not None
        ]
        payload["capacity_estimate"] = round(max(capacities), 1) if capacities else None
        voltages = [
            (charge.get("pack_volt_min"), charge.get("pack_volt_max"))
            for charge in charges
            if charge.get("pack_volt_min") is not None
        ]
        payload["pack_voltage"] = (
            {"min": min(v[0] for v in voltages), "max": max(v[1] for v in voltages)}
            if voltages else None
        )
        tyres = None
        if latest_status is not None:
            try:
                row = json.loads(latest_status["data"])
            except (TypeError, ValueError):
                row = {}
            readings = [
                row.get("ldcu_tpmsprfl"), row.get("ldcu_tpmsprfr"),
                row.get("ldcu_tpmsprrl"), row.get("ldcu_tpmsprrr"),
            ]
            if all(value is not None for value in readings):
                tyres = {
                    "ts": latest_status["ts"],
                    "tyres_kpa": readings,
                }
        payload["archive_tyres"] = tyres
        return payload


class CardataParkedView(_CardataView):
    url = "/api/xpeng/cardata/parked"
    name = "api:xpeng:cardata:parked"

    async def get(self, request: web.Request) -> web.Response:
        recorder = self._recorder(request)
        days = _days(request, 90)
        return web.json_response(await self._read(self._parked, recorder, days))

    @staticmethod
    def _parked(recorder, days: int) -> dict[str, Any]:
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        start, end = analytics.epoch_bounds(first, last, recorder.tz)
        with cardata_store.opened_read(recorder.store_path) as conn:
            samples = cardata_store.samples_between(conn, recorder.vin, start, end)
            last_sample = cardata_store.last_sample(conn, recorder.vin)
            signals_since = cardata_store.signals_since(conn, recorder.vin)
            wakes = cardata_store.wakes_between(conn, recorder.vin, start, end)
            wakes_since = cardata_store.wake_tracking_since(conn, recorder.vin)
        episodes = cardata_derive.segment_parked(
            samples, capacity_kwh=recorder.capacity_kwh, wakes=wakes
        )
        return analytics.parked_drain(
            vin=recorder.vin,
            name=recorder.name,
            usable_kwh=recorder.capacity_kwh,
            episodes=episodes,
            last_sample=last_sample,
            rate=recorder.rate,
            currency=recorder.currency,
            first_day=first,
            last_day=last,
            signals_since=signals_since,
            wakes_since=wakes_since,
            now=now,
            tz=recorder.tz,
        )


class CardataReportView(_CardataView):
    url = "/api/xpeng/cardata/report"
    name = "api:xpeng:cardata:report"

    async def get(self, request: web.Request) -> web.Response:
        recorder = self._recorder(request)
        days = _days(request, 365)
        return web.json_response(await self._read(self._report, recorder, days))

    @staticmethod
    def _report(recorder, days: int) -> dict[str, Any]:
        now = datetime.now(tz=recorder.tz)
        first, last = analytics.day_range(now, recorder.tz, days)
        start, end = analytics.epoch_bounds(first, last, recorder.tz)
        with cardata_store.opened_read(recorder.store_path) as conn:
            daily = cardata_store.daily_between(conn, recorder.vin, first, last)
            trips = cardata_store.trips_between(conn, recorder.vin, start, end)
            charges = cardata_store.charges_between(conn, recorder.vin, start, end)
            totals = cardata_store.totals(conn, recorder.vin)
        report = analytics.monthly_report(
            daily=daily, trips=trips, charges=charges,
            rate=recorder.rate, currency=recorder.currency, tz=recorder.tz,
        )
        report["period"] = {"from": first, "to": last, "days": days}
        report["lifetime"] = totals
        report["vehicle"] = {"vin": recorder.vin, "name": recorder.name}
        return report


class CardataMetaView(_CardataView):
    url = "/api/xpeng/cardata/meta"
    name = "api:xpeng:cardata:meta"

    async def get(self, request: web.Request) -> web.Response:
        recorder = recorder_for(self.hass)
        if recorder is None:
            return web.json_response({"enabled": False})
        stats = await self._read(self._stats, recorder)
        version = None
        try:
            from homeassistant.loader import async_get_integration

            integration = await async_get_integration(self.hass, DOMAIN)
            version = integration.version
        except Exception:  # noqa: BLE001 - a missing version is cosmetic
            version = None
        return web.json_response({
            "enabled": True,
            "version": version,
            "vehicle": {
                "vin": recorder.vin,
                "name": recorder.name,
                "model": recorder.model,
                "capacity_kwh": recorder.capacity_kwh,
            },
            "rate": recorder.rate,
            "currency": recorder.currency,
            "retention_days": recorder.retention_days,
            "recorder": stats,
        })

    @staticmethod
    def _stats(recorder) -> dict[str, Any]:
        payload = dict(recorder.stats)
        with cardata_store.opened_read(recorder.store_path) as conn:
            payload["samples"] = cardata_store.sample_count(conn, recorder.vin)
            payload["oldest_sample"] = cardata_store.oldest_sample(conn, recorder.vin)
            payload["newest_sample"] = cardata_store.newest_sample(conn, recorder.vin)
            last_sample = cardata_store.last_sample(conn, recorder.vin)
        payload["live"] = analytics.live_state(last_sample)
        return payload


class CardataImportView(_CardataView):
    """Status of the backfill watcher, and the ZIP upload endpoint.

    An upload is written into the watched folder under a temporary name and
    renamed only when complete, so a scan can never pick up half a file. The
    parse itself happens on the importer's thread: a 23 MB export is tens of
    seconds of CPU, which must not be held in an HTTP request.
    """

    url = "/api/xpeng/cardata/import"
    name = "api:xpeng:cardata:import"

    async def get(self, request: web.Request) -> web.Response:
        importer = importer_for(self.hass)
        if importer is None:
            return web.json_response({"enabled": False})
        stats = await self.hass.async_add_executor_job(lambda: importer.stats)
        return web.json_response({"enabled": True, **stats})

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not getattr(user, "is_admin", False):
            raise web.HTTPForbidden(reason="Administrator only")
        importer = importer_for(self.hass)
        if importer is None:
            raise web.HTTPServiceUnavailable(reason="Local recording is not enabled")

        directory = importer.directory
        incoming = os.path.join(directory, ".uploads")
        # Explicit private mode + exist_ok (issue #81): the positional bools
        # this used to pass made a fresh directory mode 0001.
        await self.hass.async_add_executor_job(
            _ensure_private_uploads_dir, incoming
        )
        await self.hass.async_add_executor_job(
            _cleanup_abandoned_uploads, incoming
        )

        saved: str | None = None
        temp: str | None = None
        try:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name != "file":
                    continue
                filename = os.path.basename(part.filename or "export.zip")
                if not filename.lower().endswith(".zip"):
                    raise web.HTTPBadRequest(reason="Expected a .zip export")
                temp = os.path.join(
                    incoming, f"{os.getpid()}-{uuid.uuid4().hex}.part"
                )
                handle = await self.hass.async_add_executor_job(
                    _open_private_upload, temp
                )
                size = 0
                try:
                    while True:
                        chunk = await part.read_chunk(256 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES:
                            raise web.HTTPRequestEntityTooLarge(
                                max_size=MAX_UPLOAD_BYTES, actual_size=size
                            )
                        await self.hass.async_add_executor_job(handle.write, chunk)
                    await self.hass.async_add_executor_job(handle.flush)
                    await self.hass.async_add_executor_job(
                        os.fsync, handle.fileno()
                    )
                finally:
                    await self.hass.async_add_executor_job(handle.close)
                if size == 0:
                    raise web.HTTPBadRequest(reason="Empty upload")
                saved = await self.hass.async_add_executor_job(
                    _publish_upload, temp, directory, incoming, filename
                )
                temp = None
                break
        except web.HTTPException:
            raise
        except Exception as err:  # noqa: BLE001
            raise web.HTTPBadRequest(reason=f"Upload failed: {err}") from err
        finally:
            if temp is not None:
                await self.hass.async_add_executor_job(_unlink_quiet, temp)

        if saved is None:
            raise web.HTTPBadRequest(reason="No file part in the upload")
        importer.submit(saved)
        return web.json_response({"queued": True, "file": saved}, status=202)


class CardataImportScanView(_CardataView):
    """Ask the watcher to look in its folder now, rather than on the next tick."""

    url = "/api/xpeng/cardata/import/scan"
    name = "api:xpeng:cardata:import:scan"

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not getattr(user, "is_admin", False):
            raise web.HTTPForbidden(reason="Administrator only")
        importer = importer_for(self.hass)
        if importer is None:
            raise web.HTTPServiceUnavailable(reason="Local recording is not enabled")
        importer.request_scan()
        return web.json_response({"ok": True})


class CardataGpsView(_CardataView):
    """Attach GPSLogger positions to backfilled trips, on demand."""

    url = "/api/xpeng/cardata/import/gps"
    name = "api:xpeng:cardata:import:gps"

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not getattr(user, "is_admin", False):
            raise web.HTTPForbidden(reason="Administrator only")
        importer = importer_for(self.hass)
        if importer is None:
            raise web.HTTPServiceUnavailable(reason="Local recording is not enabled")
        result = await self.hass.async_add_executor_job(importer.attach_gps)
        return web.json_response(result or {"attached": 0, "available": False})


class CardataEvconduitPullView(_CardataView):
    """Pull new export ZIPs from EVConduit now instead of on the next tick."""

    url = "/api/xpeng/cardata/import/evconduit"
    name = "api:xpeng:cardata:import:evconduit"

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not getattr(user, "is_admin", False):
            raise web.HTTPForbidden(reason="Administrator only")
        importer = importer_for(self.hass)
        if importer is None:
            raise web.HTTPServiceUnavailable(reason="Local recording is not enabled")
        result = await self.hass.async_add_executor_job(importer.pull_evconduit)
        return web.json_response(result or {"enabled": False})


class CardataSettingsView(_CardataView):
    """Update the recorder's own options from the panel.

    Home Assistant's options form is the right home for settings that affect
    entities; this view exists for two numbers the panel owns - the energy rate
    that turns kWh into money, and whether to record at all - so the empty cost
    KPI can be fixed where it is seen. It is admin-only, validates every field
    before writing, and reloads the entry so the recorder picks the change up.
    """

    url = "/api/xpeng/cardata/settings"
    name = "api:xpeng:cardata:settings"

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is not None and not getattr(user, "is_admin", False):
            raise web.HTTPForbidden(reason="Administrator only")

        entry = next(
            iter(self.hass.config_entries.async_entries(DOMAIN)), None
        )
        if entry is None:
            raise web.HTTPNotFound(reason="No XPENG entry")
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(reason="Expected a JSON body") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(reason="Expected a JSON object")

        options = dict(entry.options)
        if "rate" in body:
            raw = body.get("rate")
            try:
                rate = float(raw or 0)
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(reason="rate must be a number") from None
            if rate < 0 or rate > 10:
                raise web.HTTPBadRequest(reason="rate must be between 0 and 10")
            options[CONF_CARDATA_RATE] = rate
        if "currency" in body:
            currency = str(body.get("currency") or "").strip().upper()
            if not (2 <= len(currency) <= 4 and currency.isalpha()):
                raise web.HTTPBadRequest(reason="currency must be a 3-letter code")
            options[CONF_CARDATA_CURRENCY] = currency
        if "retention_days" in body:
            try:
                days = int(body.get("retention_days"))
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(reason="retention_days must be an integer") from None
            if not 30 <= days <= 3650:
                raise web.HTTPBadRequest(reason="retention_days must be 30-3650")
            options[CONF_CARDATA_RETENTION_DAYS] = days
        if "enabled" in body:
            options[CONF_CARDATA_ENABLED] = bool(body.get("enabled"))
        if "evconduit_enabled" in body:
            options[CONF_CARDATA_EVCONDUIT_ENABLED] = bool(body.get("evconduit_enabled"))
        if "evconduit_url" in body:
            url = str(body.get("evconduit_url") or "").strip()
            if not url.startswith(("https://", "http://")) or len(url) > 300:
                raise web.HTTPBadRequest(
                    reason="evconduit_url must be an http(s) origin"
                )
            options[CONF_CARDATA_EVCONDUIT_URL] = url.rstrip("/")
        if body.get("evconduit_clear_key"):
            options.pop(CONF_CARDATA_EVCONDUIT_KEY, None)
        if "evconduit_key" in body:
            key = str(body.get("evconduit_key") or "").strip()
            if key:
                if len(key) > 200:
                    raise web.HTTPBadRequest(reason="evconduit_key is too long")
                options[CONF_CARDATA_EVCONDUIT_KEY] = key
        if "gps_db" in body:
            path = str(body.get("gps_db") or "").strip()
            if not path.startswith("/") or len(path) > 300:
                raise web.HTTPBadRequest(reason="gps_db must be an absolute path")
            options[CONF_CARDATA_GPS_DB] = path
        if "gps_device" in body:
            device = str(body.get("gps_device") or "").strip()
            if len(device) > 200:
                raise web.HTTPBadRequest(reason="gps_device is too long")
            options[CONF_CARDATA_GPS_DEVICE] = device
        if "import_dir" in body:
            folder = str(body.get("import_dir") or "").strip()
            if not folder.startswith("/") or len(folder) > 300:
                raise web.HTTPBadRequest(reason="import_dir must be an absolute path")
            options[CONF_CARDATA_IMPORT_DIR] = folder

        self.hass.config_entries.async_update_entry(entry, options=options)
        await self.hass.config_entries.async_reload(entry.entry_id)
        return web.json_response({"ok": True})


VIEWS: tuple[type[_CardataView], ...] = (
    CardataOverviewView,
    CardataTripsView,
    CardataChargingView,
    CardataChargeCostView,
    CardataBatteryView,
    CardataParkedView,
    CardataReportView,
    CardataMetaView,
    CardataSettingsView,
    CardataImportView,
    CardataImportScanView,
    CardataGpsView,
    CardataEvconduitPullView,
)


def async_register_views(hass: HomeAssistant) -> None:
    """Register every view once per Home Assistant process."""
    registered = hass.data.setdefault("_xpeng_cardata_views", set())
    for view in VIEWS:
        if view.name in registered:
            continue
        hass.http.register_view(view(hass))
        registered.add(view.name)
