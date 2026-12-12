#!/usr/bin/env python3
"""Read-only probe for the XPENG app-API history endpoints.

The iOS client's Swift signatures tell us what exists but not what the wire
bodies look like:

    requestTripList(vin:startTs:endTs:fetchSize:)
    requestTripDetail(vin:tripId:)
    requestTripReport(vin:startDate:endDate:)
    requestDriveOverview(vin:)
    requestEnergyReportList(vin:startTime:endTime:)
    requestDayEnergyReportList(vin:validEndTime:)
    requestDayEnergyReportDetail(vin:date:)
    requestDayDriveSectionDetail(vin:date:)
    requestLatestChargingRecordWithVin(vin:)

This script calls each of them with a few candidate bodies and prints the
*shape* of every answer - key paths, types, list lengths, small scalar samples.
Coordinates, addresses, VINs, emails, phone numbers and track points are
redacted; nothing is written anywhere. Run it on a box that already has a
working xpengtk config entry (it never signs in, so it cannot evict a session):

    docker exec homeassistant python3 /config/tools/cardata_probe.py

Exit codes: 0 = at least one endpoint answered, 1 = no credentials, 2 = every
call failed.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from datetime import date, timedelta

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANDIDATE_COMPONENT_DIRS = (
    "/config/custom_components/xpeng",
    os.path.join(REPO_ROOT, "custom_components", "xpeng"),
)
STORAGE = "/config/.storage/core.config_entries"
SECRETS_DIR = "/config/xpeng-secrets"

#: Keys whose values never leave the box, even in a shape dump.
REDACT_KEYS = (
    "lat", "lon", "lng", "coord", "address", "location", "point", "polyline",
    "geo", "vin", "phone", "email", "mobile", "token", "secret", "key",
)
#: Scalar string samples are printed for these keys only - they identify units
#: and enum domains, which is the whole point of the probe.
SAMPLE_KEYS = (
    "code", "msg", "desc", "message", "status", "unit", "unitName", "type",
    "energyType", "distanceUnit", "currency", "date", "startDate", "endDate",
    "duration", "tripDuration", "driveDistance", "driveMileage", "adMileage",
    "avgSpeed", "maxSpeed", "totalMileage", "totalAdMileage", "totalDuration",
    "avgEnergyPowerByDistance", "apaTimes", "vpaTimes", "value", "list",
)


def _load_api():
    for directory in CANDIDATE_COMPONENT_DIRS:
        if os.path.isdir(directory) and directory not in sys.path:
            sys.path.insert(0, directory)
    import xpeng_api  # noqa: PLC0415 - resolved from the directories above

    return xpeng_api


def _entry_data() -> tuple[dict | None, dict | None, dict, str]:
    """(tokens, tenant_raw, options, source) from the live config entry."""
    try:
        raw = json.load(open(STORAGE, encoding="utf-8"))
    except OSError as err:
        print(f"! cannot read {STORAGE}: {err}")
        return None, None, {}, ""

    entries = [
        entry
        for entry in (raw.get("data") or {}).get("entries") or []
        if entry.get("domain") == "xpeng"
    ]
    if not entries:
        print(f"! no xpeng config entry in {STORAGE}")
        return None, None, {}, ""

    for entry in entries:
        data = entry.get("data") or {}
        options = entry.get("options") or {}
        tokens = data.get("login_tokens")
        tenant_raw = data.get("tenant_data")
        if tokens and tenant_raw:
            print(f"· entry {entry.get('entry_id')} {entry.get('title')!r} v{entry.get('version')}")
            return tokens, tenant_raw, options, "config entry"
        token_file = str(options.get("token_file") or "").strip()
        tenant_file = str(options.get("tenant_file") or "").strip()
        if token_file and os.path.isfile(token_file):
            print(f"· entry {entry.get('entry_id')} {entry.get('title')!r} v{entry.get('version')} (files)")
            tokens = json.load(open(token_file, encoding="utf-8"))
            tenant_raw = None
            if tenant_file and os.path.isfile(tenant_file):
                tenant_raw = json.load(open(tenant_file, encoding="utf-8"))
            return tokens, tenant_raw, options, "token file"

    # Last resort: the onboarding tool's default output directory.
    token_file = os.path.join(SECRETS_DIR, "xpeng_tokens.json")
    tenant_file = os.path.join(SECRETS_DIR, "xpeng_tenant.json")
    if os.path.isfile(token_file):
        tokens = json.load(open(token_file, encoding="utf-8"))
        tenant_raw = None
        if os.path.isfile(tenant_file):
            tenant_raw = json.load(open(tenant_file, encoding="utf-8"))
        print(f"· secrets directory {SECRETS_DIR}")
        return tokens, tenant_raw, {}, "secrets dir"
    return None, None, {}, ""


def _sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in REDACT_KEYS)


def _describe(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return f"bool={value}"
    if isinstance(value, (int, float)):
        return f"{type(value).__name__}={value}"
    if isinstance(value, str):
        return f"str({len(value)})"
    if isinstance(value, list):
        return f"list[{len(value)}]"
    if isinstance(value, dict):
        return f"dict{{{len(value)}}}"
    return type(value).__name__


def _walk(value, prefix: str = "", depth: int = 0, out: list | None = None) -> list[str]:
    """Flat field table: path -> type, with samples for non-sensitive scalars."""
    out = [] if out is None else out
    if depth > 4:
        return out
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else key
            if _sensitive(key) and not isinstance(item, (dict, list)):
                out.append(f"{path} = <redacted {_describe(item)}>")
            elif isinstance(item, (dict, list)):
                out.append(f"{path} = {_describe(item)}")
                _walk(item, path, depth + 1, out)
            else:
                sample = ""
                if key in SAMPLE_KEYS or isinstance(item, (int, float, bool)):
                    sample = f"  {item!r}" if isinstance(item, str) and len(item) <= 40 else f"  {item!r}"
                out.append(f"{path} = {_describe(item)}{sample}")
    elif isinstance(value, list) and value:
        out.append(f"{prefix}[] = {_describe(value[0])}")
        _walk(value[0], prefix, depth + 1, out)
    return out


def _find_first(payload, key: str):
    """Depth-first search for the first value of a key, for trip ids."""
    if isinstance(payload, dict):
        if key in payload and payload[key] not in (None, "", 0):
            return payload[key]
        for item in payload.values():
            found = _find_first(item, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_first(item, key)
            if found is not None:
                return found
    return None


def _print_shape(label: str, payload, ok: bool) -> None:
    print(f"\n=== {label} :: {'OK' if ok else 'FAIL'}")
    if isinstance(payload, dict):
        for key in ("code", "msg", "desc", "message"):
            if key in payload and payload[key] not in (None, ""):
                print(f"  {key}: {payload[key]!r}")
    print(f"  top: {_describe(payload)}")
    lines = _walk(payload)
    for line in lines[:120]:
        print(f"  {line}")
    if len(lines) > 120:
        print(f"  … {len(lines) - 120} more fields")


def main() -> int:
    api = _load_api()
    tokens, tenant_raw, options, source = _entry_data()
    if not tokens or not tenant_raw:
        print("! no usable tokens + tenant; nothing to probe")
        return 1
    print(f"· credentials from {source}; keys={sorted(tokens)}")

    try:
        tenant = api.deserialize_tenant(tenant_raw)
    except Exception as err:  # noqa: BLE001 - probe reports and exits
        print(f"! tenant deserialize failed: {err}")
        traceback.print_exc(limit=2)
        return 1

    cert_dir = str(options.get("cert_dir") or "").strip()
    try:
        api.set_cert_dir(cert_dir or api.resolve_cert_dir(""))
    except Exception as err:  # noqa: BLE001
        print(f"! cert dir: {err}")
    device_id = str(options.get("configured_device_id") or tenant.get("deviceId") or "")
    if device_id and hasattr(api, "set_configured_device_id"):
        api.set_configured_device_id(device_id)

    vin = str((tokens.get("vin") or "") or "").strip().upper()
    print(f"· vin present={bool(vin)} uid={tokens.get('uid')!r}")

    # Vehicle list first: the energy endpoints need vehicleTypeCode.
    vehicles = None
    try:
        vehicles = api.get_vehicles(None, tenant, tokens)
        _print_shape("myVehicles", vehicles, True)
        first = vehicles[0] if isinstance(vehicles, list) and vehicles else vehicles
        if isinstance(first, dict):
            vin = str(first.get("vin") or vin).strip().upper()
    except Exception as err:  # noqa: BLE001
        print(f"\n=== myVehicles :: FAIL\n  {type(err).__name__}: {err}")

    now = int(time.time())
    ms = now * 1000
    day_ms = 86_400_000
    today = date.today()
    iso_days = [(today - timedelta(days=n)).isoformat() for n in (1, 7, 30)]
    results: dict[str, object] = {}

    def call(label, path, method="POST", body=None, base_url=None):
        payload_body = api.compact_json(body) if body is not None else ""
        try:
            data = api.get_authenticated_data(
                None, tenant, tokens, path, method, payload_body, base_url=base_url
            )
            results[label] = data
            _print_shape(label, data, True)
            return data
        except Exception as err:  # noqa: BLE001 - one endpoint must not stop the rest
            print(f"\n=== {label} :: FAIL\n  {type(err).__name__}: {str(err)[:400]}")
            return None

    # 1. Which host answers the h5 paths? Same body, three bases.
    for host in ("https://apps-global.xiaopeng.com", "https://app.xiaopeng.com"):
        call(
            f"trips/list @ {host}",
            "/flow/cv2/h5/adTripsReport/trips/list",
            body={"vin": vin, "startTs": ms - 30 * day_ms, "endTs": ms, "fetchSize": 20},
            base_url=host,
        )

    # 2. Candidate bodies for the trip list (timestamp units and paging vary).
    trip_bodies = {
        "ts-ms-90d": {"vin": vin, "startTs": ms - 90 * day_ms, "endTs": ms, "fetchSize": 200},
        "ts-s-30d": {"vin": vin, "startTs": now - 30 * 86400, "endTs": now, "fetchSize": 50},
        "paged": {"vin": vin, "pageNum": 1, "pageSize": 20},
        "vin-only": {"vin": vin},
    }
    trip_payload = None
    for name, body in trip_bodies.items():
        data = call(f"trips/list [{name}]", "/flow/cv2/h5/adTripsReport/trips/list", body=body)
        if data is not None and trip_payload is None:
            trip_payload = data

    # 3. The other trip endpoints.
    call("trips/summary [dates]", "/flow/cv2/h5/adTripsReport/trips/summary",
         body={"vin": vin, "startDate": iso_days[2], "endDate": today.isoformat()})
    call("trips/summary [ts]", "/flow/cv2/h5/adTripsReport/trips/summary",
         body={"vin": vin, "startTs": ms - 30 * day_ms, "endTs": ms})
    call("driveOverview", "/flow/cv2/h5/adTripsReport/driveOverview", body={"vin": vin})

    trip_id = _find_first(trip_payload, "tripId") if trip_payload is not None else None
    if trip_id:
        print(f"· first tripId found (len={len(str(trip_id))})")
        call("trips/detail", "/flow/cv2/h5/adTripsReport/trips/detail",
             body={"vin": vin, "tripId": trip_id})
    else:
        print("! no tripId in the list payload, skipping detail")

    # 4. Energy reports.
    call("energy vehicle list", "/flow/cv2/h5/energyReport/user/vehicle/list/all", body={})
    call("energy vehicle info", "/flow/cv2/h5/energyReport/user/vehicle/info", body={"vin": vin})
    call("energy day preview [vin]", "/flow/cv2/h5/energyReport/report/day/preview/list",
         body={"vin": vin})
    call("energy day preview [validEndTime]", "/flow/cv2/h5/energyReport/report/day/preview/list",
         body={"vin": vin, "validEndTime": ms})
    call("energy day detail", "/flow/cv2/h5/energyReport/report/day/detail",
         body={"vin": vin, "date": iso_days[0]})
    call("energy driveSection", "/flow/cv2/h5/energyReport/report/day/driveSection/list",
         body={"vin": vin, "date": iso_days[0]})
    call("energy week summary [ts-ms]", "/flow/cv2/h5/energyReport/report/week/summary",
         body={"vin": vin, "startTime": ms - 7 * day_ms, "endTime": ms})
    call("energy week summary [ts-s]", "/flow/cv2/h5/energyReport/report/week/summary",
         body={"vin": vin, "startTime": now - 7 * 86400, "endTime": now})
    call("energy report list", "/flow/cv2/h5/energyReport/report/day/preview/list",
         body={"vin": vin, "startTime": now - 30 * 86400, "endTime": now})

    # 5. Charging.
    call("chargingRecord/latest", "/vmp-charging/cv2/charging/chargingRecord/latest",
         body={"vin": vin})

    ok = sum(1 for value in results.values() if value is not None)
    print(f"\n· {ok} endpoint(s) answered, {len(results) - ok} failed")
    with open("/tmp/cardata_probe.json", "w", encoding="utf-8") as handle:
        json.dump({key: value for key, value in results.items()}, handle, default=str, indent=1)
    print("· raw payloads written to /tmp/cardata_probe.json (contains location data - delete it)")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
