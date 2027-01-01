# XPENG Data — local trips, charging and backfill

**XPENG Data** is the integration's local history panel. It records the telemetry
the car already sends, derives trips and charging sessions, and can backfill the
month before you installed it from an XPENG Data Act export. It is **opt-in** and
everything stays on your Home Assistant instance.

## Enabling it

**Settings → Devices & Services → Xpengtk → Configure → Local recording
(XPENG Data panel)**.

The **XPENG Data** sidebar entry is present only while that box is ticked. Turning
recording off removes the entry again but keeps every trip, charge and sample
already recorded; the car's entities are never affected. The setting is stored as
`cardata_enabled`.

## What it records

One row per accepted vehicle state, throttled by activity:

| Activity | One row every |
| --- | --- |
| Driving | 30 s |
| Charging | 60 s |
| Parked | 15 min |

A row is also written on any activity change (plugged in, charging started,
driving started), on a state-of-charge step of 1 % or more, and on an odometer
step of 1 km or more.

The recorded fields are the ones the car reports: state of charge, range,
odometer, speed, position and heading, charger power, charging/plugged flags,
gear, cabin temperature and the four tyre pressures. Trips, charges and day
rollups are derived from those rows and rebuilt idempotently.

Trip distance prefers the odometer; a confirmed unchanged odometer does not fall
back to speed, and a speed-only trip is bounded to short intervals actually
observed moving, so sparse samples and stops do not invent distance. A long
network outage stays one trip when the odometer advanced plausibly across it.
A live charge's power integral only spans intervals observed charging, records
the fraction of the session it covered, and marks the row estimated when that
coverage is incomplete (issues #74 and #80). Unmeasured power-curve points use
the SoC change over a trailing 60 s window and are capped at the session's
measured peak, so a queued pair of 1 % SoC steps cannot read as thousands of kW
(issue #87).

## Parked drain

The **Parked** tab shows what the car lost while it stood still, and what was
running at the time. A park session is a run of parked, unplugged samples, and
its drain is the charge at the end minus the start — priced at your configured
rate. Alongside each session it records whether **X-Guard** was on, whether the
**12 V socket** (trunk power) was on, whether **A/C or heating** ran, whether the
battery was preheating, and how hot the cabin got.

Sessions of four hours or more are compared by condition: the page shows the
drain rate with X-Guard on against off, and the same for the socket, climate and
a hot cabin, plus a small table of the X-Guard and 12 V socket combinations. The
figures are an association, not proof — those things often run together — and
the page says so.

The page also counts **wake-ups**. A sleeping car answers a query with a tiny
stub that carries nothing, so it is not data; a car that has woken sends a full
state. A wake is recorded when a full state arrives after at least ten minutes
without one — one event per wake, however long the car stays awake. Each wake is
put down to this integration (a force-upload it sent) or to the car itself, so
the "Wakes" figure also answers whether the integration is the thing waking it.

Two limitations are stated in the panel:

* Charge is reported in **whole percent**, so only long parks give a rate that
  survives the rounding. A short session is listed but not compared.
* A frame that does not report a signal is **unknown**, never "off", and a
  session is compared only when the signal was reported for most of it and was
  clearly on or clearly off throughout. Signals
  are recorded from when you install this version; earlier sessions show drain
  only.

The daily reset follows Home Assistant's configured timezone (including the
hour of a DST-change day), and a SoC drop spanning midnight is re-baselined
rather than credited to either day without evidence (issue #86).

## Backfill from a Data Act export

The export is a ZIP requested at <https://www.xpeng.com/data-act/>. Request it
signed in as the **vehicle owner's (master) account** — the account this
integration runs on is a shared user, and XPENG delivers the archive to the
owner. The importer needs no XPENG login at all.

Put the ZIP in the watched folder (`/share/xpeng-data` by default) or upload it
on the **Backfill** tab. Uploads are staged privately under `.uploads`, published
under a collision-safe unique name and queued once complete (issue #81). The
importer:

* takes the newest export first and skips a file whose 31-day window already has
  25 or more archived days, so a Drive folder of daily rolling exports does not
  re-import the same month dozens of times;
* deduplicates identical files by SHA-256;
* imports only what ends **before** the oldest local sample, so a backfill can
  never duplicate or overwrite a drive the car reported live;
* keeps the ZIP under `imported/` (or `covered/`, `failed/`), so nothing is lost.

Every remaining CSV column is archived at one row per minute per dataset, in
addition to the derived trips and charges.

An export charge is measured from the car's 1 Hz data. When it covers a charge
that was also recorded live, the export replaces the live estimate: **Energy** is
what reached the battery and **Charger drew** is what the charger supplied, which
is the figure on a charging receipt. The export for a day arrives T-1, so a
charge recorded live today is corrected when that day's file is imported.

### Automatic pull from EVConduit

If your exports are also stored in an [EVConduit](https://evconduit.com) account,
XPENG Data can fetch them without touching the folder. Enter the **API key from
your EVConduit profile** — in **Settings → Devices & Services → Xpengtk →
Configure** (EVConduit API key, EVConduit API base URL, and *Pull export files
from EVConduit*), or on the Backfill tab, which writes the same options. The key
is the same one the EVConduit Home Assistant integration uses. Every six hours it:

1. lists `GET /api/v1/xpeng/export-files` (read-only, `updated_since` watermark,
   no other endpoint is called);
2. skips a file whose rolling window — including its newest day — is already
   recorded;
3. downloads the rest through the short-lived signed URL the listing returns
   (no key is held open for the transfer) and imports them exactly like a folder
   ZIP.

The key needs no write scope and is stored in the config entry; **Remove key**
clears it. `Pull now` runs the same cycle immediately. A listing is one request
per page and the signed download does not spend the API-key rate limit. A file
whose download or import failed holds the watermark so the next pull retries it;
a partial page traversal writes no new boundary and reports the pull as
incomplete (issue #75).

## GPS tracks

A Data Act export contains **no coordinates**. If GPSLogger writes its database
(default `/config/gps/gpslogger.db`), the Backfill tab can attach the car
tracker's fixes to backfilled trips: fixes worse than 150 m are dropped, the
track is kept at one point a minute, and a trip needs at least two fixes. Only
export trips without a track are touched; a live trip keeps the car's own GPS.
Trip detail draws the result on an OpenStreetMap map; a single recorded position
is shown as a marker and is not presented as a complete route (issue #82).

## The delta: what the GDPR export has that local history does not

XPENG Data is a **subset of the vehicle data in the GDPR export** — downsampled,
and partly derived rather than measured. The export is the only source for the
high-rate signals; GPSLogger is the only source for coordinates.

| Signal | GDPR export | XPENG Data (live) | GPSLogger |
| --- | --- | --- | --- |
| Trip distance, speeds | yes, 1 Hz | derived, 30 s | no |
| Drive energy, regen | measured, pack V × A | state-of-charge estimate | no |
| Charge energy, taper | charger input + energy at the cells | state-of-charge estimate, 60 s | no |
| Pack voltage, current, temperature | yes | no — SoC, charge power and range are the pack-level readings | no |
| Motor rpm, torque, temperature | yes | no | no |
| Acceleration, steering, pedals | yes | no | no |
| Tyre pressures | yes (status dataset) | yes, in samples | no |
| Doors, windows, trunk | yes, as history | current state only | no |
| GPS position | **none** | yes (car/device tracker) | yes |
| Cadence | 1 Hz | 30 / 60 / 900 s | about once a minute |
| History | rolling 30 days per request, T-1 | from the moment you enable it | the tracker's own range |
| Account needed | owner Data Act request | this integration's account | the GPSLogger app |

In one line: **GDPR export ⊇ local vehicle history**, and **GDPR export ∩ GPS = ∅**.

### What that means in practice

* **Without a backfill** there is no pack voltage/current/temperature, no motor
  data, no acceleration or steering, no historical door/window state — and trip
  and charge energy are estimated from the state of charge, not measured.
* **After importing an export**, every column above is kept at one row per
  minute, so those signals exist historically — but at 1/60th of the export's
  rate. The ZIP is retained if you need full resolution later.
* **GPS is the exception in the other direction.** The export has no coordinates
  at all; a live trip and a GPSLogger-backed backfill are the only ways to draw a
  route.

## Storage

| Item | Size |
| --- | --- |
| Live samples | small (~96 parked rows/day plus driving) |
| Backfilled archive | ~44 MB per car-month including trips and charges |
| Retained | samples and archive pruned after 730 days (configurable 30–3650); trips, charges and day rollups are never pruned |

The database is `/config/xpeng-cardata/<VIN>.db`, inside the Home Assistant
config directory, so it is included in a normal backup. Schema migrations are
transactional and only advance the version after the resulting columns are
verified; a newer schema is refused without changing its metadata. Status and
analytics read through a read-only connection, so a writer lock or a missing
file is reported as unavailable rather than as an empty history (issues #84 and
#85).

## Limits

* The export is **T-1 and rolling roughly 30 days**. Request it at least monthly
  to avoid a gap.
* There is **no automatic portal download**. The owner requests the ZIP; the
  import side is automatic once it is in the watched folder.
* A backfilled trip has no map unless GPSLogger (or another local tracker) covers
  that time.
* Trip and charge energy from live recording is a state-of-charge estimate.
  XPENG does not report motor power to this integration.
