# XPENG Data — the local trip, charging and energy panel

The integration already receives everything the car reports. **XPENG Data** is the
durable half: a small SQLite store under the Home Assistant config directory and
a sidebar panel that turns it into trips, charging sessions, efficiency and
monthly reports — locally, with no EVConduit or other cloud in the loop.

Recording is **opt-in**, and the panel is only there while it is on. On a fresh
install there is no **XPENG Data** sidebar entry: open
**Settings → Devices & Services → Xpengtk → Configure** and tick
**Local recording (XPENG Data panel)**. The entry reloads, the panel appears, and
it records from that moment on. Turning recording off removes the sidebar entry
again. Nothing else in the integration changes either way.

## What it records

One row per state the integration accepts, throttled so a drive is not a million
rows:

| Activity | One row every |
|---|---|
| Driving | 30 s |
| Charging | 60 s |
| Parked | 15 min |

A row also carries any activity change (plugged in, started charging, started
driving), a state-of-charge step of 1 % or more, and an odometer step of 1 km or
more. The fields are the ones the car reports: state of charge, range, odometer,
speed, position, heading, charger power, charging/plugged flags, gear, cabin
temperature and the four tyre pressures. Four parked-drain causes are recorded
with every row too: **X-Guard**, the **12 V socket** (trunk power), climate
(A/C, heating, a heated seat or steering wheel) and **battery preheating**. Each
is tri-state — on, off, or "the frame did not say" — and silence is never read as
off.

Rows are written by one background thread from a bounded queue; a slow disk drops
and counts frames rather than growing a backlog or blocking Home Assistant.

## What it derives

Trips, charges and day rollups are **rebuilt from the samples** every five
minutes for the last three days. They are not a second source of truth, so a
segmentation fix repairs history instead of needing a migration.

* **A trip** is a run of moving samples. Two runs separated by less than ten
  minutes are one drive (a red light is not the end of a trip); a trip under
  90 s or 300 m is noise. Distance uses the odometer when both ends have it —
  a freshly confirmed unchanged reading is evidence of no travel, not a reason
  to fall back to speed. Without an odometer, speed is integrated only across
  short intervals whose two ends were observed moving, so explicit stops and
  sparse samples do not invent distance; moving time is bounded the same way
  (issue #80). A network outage stays one trip when the odometer advanced at a
  car-like rate across it, and that real distance is kept.
* **A charge** is a run of charging samples, merged across gaps up to fifteen
  minutes. A session under 0.3 kWh is a top-up blip, not a charge. Above 20 kW
  peak it is marked DC. The charger-power integral counts only intervals whose
  two ends were actually observed charging: an idle/unknown sample inside a
  session is a boundary, never bridged by the next charging sample's power.
  The session records `coverage` (the fraction of its time with valid charging
  power) and stays `estimated` when that coverage is below 90 %, even if the
  SoC estimate happens to agree (issue #74).
* **Days** are the household's local days (`hass.config.time_zone`), never UTC: a
  07:00 Sydney commute must not land on the previous day's chart.

## Parked drain

The **Parked** tab answers "what is draining the car while it stands?". A park
session is a run of parked, unplugged samples; its drain is the state of charge
at the end minus the start, priced at the configured energy rate. Sessions of
four hours or more are also compared by what was running during them — X-Guard
on against off, the 12 V socket, climate, battery preheating, and a cabin at
40 °C or more — and a pair table shows the two the owner leaves on most.

Three rules keep the reading honest:

* **Charge is reported in whole percent.** A 15-minute interval that crosses a
  1 % boundary reads as 4 %/h and one that does not reads as zero, so only long
  parks are used for rates; a short session is listed but not compared.
* **A missing signal is not an "off".** Exposure is counted only over intervals
  that reported the flag, and a session joins a comparison only when the flag
  was reported for at least half of it and was clearly on or clearly off for
  that time; a comparison with too little time on either side says "not enough
  data" instead of inventing a cause.
* **An implausible step is shown but excluded.** A parked G6 loses at most about
  2 %/h even with X-Guard recording, so a faster drop means a drive the push
  stream never described; the session is listed as "likely a drive" and left out
  of the totals.
* **Midnight is Home Assistant's midnight.** The accumulator rolls over and
  records its reset metadata in `hass.config.time_zone` with that date's IANA
  offset, so DST-change days are not an hour out. A SoC drop spanning midnight
  has no evidence for a precise day and is re-baselined instead of being
  attributed to today (issue #86).

The comparison is an association, not proof: X-Guard, the socket and the climate
often run together, and nobody switches them at random. The page says so.

**Signals start when this version does.** A store written before schema 5 has no
cause columns; those sessions show drain only, and the tab says from when the
signals are recorded.

**Wakes are counted from the frame stream, not from the samples.** A sleeping car
answers a query with a ~248-byte stub and the MQTT client drops it, so it never
becomes a row; a car that has woken sends a 4.9 KB full state. A wake is recorded
when a full state follows at least ten minutes without one (schema 6,
`wakes`), which is the car booting its telemetry after being asleep — partial
frames are the chatter of a car that is already awake and are not counted. Each
wake is attributed either to this integration (a force-upload sent within the
previous five minutes, from the watchdog, a button, or the active cadence) or to
the car itself; the tab shows the count, the per-day rate and how many were
self-inflicted. `drain_kwh_per_wake` divides only the drain inside the watched
window by the wakes recorded there — the park's drain prorated by time, not a
measurement of what one wake costs — and is withheld until twelve hours of
parked time have been watched; `drain_kwh_tracked` carries the numerator.

## What is estimated, and what is not

The panel states this in the UI where it matters:

* **Trip energy is a state-of-charge estimate** — `(soc_start - soc_end) × usable
  pack kWh` — because XPENG does not report motor power to this integration. A
  charge's energy is the same estimate, cross-checked against the charger power
  the car did report; a charge that never reported power is flagged `est.`. The
  car's `chargeStatistics.usageElectricity` is `addedRange × 0.15 kWh/km` — its
  range estimate converted at a fixed rate — so it never overrides either; it is
  only a flagged last resort when neither the SoC nor power can give a value,
  and its block is matched to a session only when `addedRange` and its own
  `chargeTime` agree closely.
* **The live charge curve never turns a queued SoC step into an impossible
  charger.** Points with no reported power use the state-of-charge change over a
  trailing 60 s window, and are capped at the session's measured peak power; a
  1 s pair of 1 % steps can no longer read as 1,440-2,880 kW (issue #87).
* **Pack health is not shown as a percentage.** State of health needs a capacity
  measurement the car does not report here. The Battery tab shows charge habits,
  AC/DC mix and range instead of an invented number.
* **GPS tracks depend on the car reporting positions.** A trip with no fix says so
  rather than drawing a straight line. A single position is shown as a marker
  and is not called a complete route (issue #82).

## Backfill from a Data Act export

The recorder starts when you enable it; a Data Act ZIP is how the month before
that gets into the same charts.

**Which account requests it.** The form at <https://www.xpeng.com/data-act/> is
a data-subject request, and XPENG delivers the archive to the **vehicle owner's
account**. The account this integration is signed in with is a *shared* account
(that is the whole point of the [dedicated-account setup](https://github.com/xpengtoolkit/xpengtoolkit#use-a-dedicated-account---do-not-use-your-primary-account)),
so it is not the account to request from. Use the master/owner login in a
browser, once per request. Nothing here logs in to XPENG: the importer only reads
the ZIP you already have.

**Two ways in.**

1. **Upload** it on the Backfill tab of the panel (max 250 MB). Uploads are
   staged in a private temporary directory under `.uploads`, published under a
   name no concurrent upload can overwrite, and queued once complete
   (issue #81).
2. **Drop it in the watched folder**, default `/share/xpeng-data/`. The folder is
   scanned at startup and every 15 minutes, and a **Scan now** button forces it.

For a Google Drive archive, sync that folder into the watched path with any tool
you already run, for example:

```bash
rclone copy "gdrive:XPENG Data" /share/xpeng-data --include "*.zip"
```

The Google Drive Backup add-on keeps Home Assistant backups, not arbitrary
files, so it is not the bridge to use here. The watched folder is deliberately
just a path: rclone, a desktop sync client, Samba or `scp` all work.

**What is imported.** Only an archive whose driving datasets all name this car's
VIN (or a masked VIN that matches it) is written; a foreign or mixed-VIN archive
is refused before anything is stored and the attempt is recorded as failed. The
full archive plus the two session tables:

* **Every remaining signal**, at one row per minute per dataset
  (`driving_operation`, `driving_power_energy`, `driving_status`), kept as the
  original CSV row in JSON. That is the doors, windows, tyre pressures, motor
  rpm/torque/temperatures, accelerations and steering angle the session tables
  do not use. A measured month is ~96,000 rows and ~44 MB including the session
  tables; it is pruned with the same retention setting.
* **Trips**, with distance, energy, regen, state of charge, odometer, speeds,
  pack temperatures, energy coverage and driving dynamics (longitudinal and
  lateral acceleration, steering angle).
* **Charging sessions**, with cell energy, charger input energy, state of
  charge, peak/mean power, pack voltage range, pack temperatures, curve,
  coverage and the capacity it implies.

The parse rules are the same measured rules
the EVConduit pipeline uses (current is negative into the pack, charging is
`ldcu_chrgpwr`, CAN sentinels are absence, gear 4 is Park). Pack cell energy is
the signed net `-V × I`: a discharge interval inside a charging window subtracts
from it, while charger input energy is kept separately (issue #73). Each gets
`origin = export` and a `export:` id derived from its start instant, so
re-importing an overlapping rolling window reconciles rather than duplicates:
for one car, two sessions whose intervals overlap are the same event, and the
fuller record wins whatever the import order — a contained prefix or suffix
never replaces a complete session. An overlap that is neither contained is a
conflict: the existing rows are kept and the import reports it. A manual charge
cost (a saved zero included) moves with the session when a fuller export or a
measured export replaces the live estimate; differing manual prices are left
alone as a conflict.

The folder watcher and the EVConduit pull skip only a file/item whose exact
content digest (or provider id) was imported successfully before. An assumed
rolling window with most days archived is not proof that a ZIP is covered, so
the file is still imported when in doubt.

**Maps.** A trip detail page draws the recorded positions on a map (Leaflet,
bundled with the integration; tiles come from Esri's street basemap, so the
browser needs internet). Start and end are marked, and the page falls back to a
plain SVG route if the map cannot load. The tiles are deliberately not taken
from openstreetmap.org's own tile server: its usage policy does not allow an app
to use it as a default, and it answers non-browser clients with a 403 "Access
blocked — not following tile usage policy" tile. `TILE_URL` at the top of
`www/cardata-panel.js` is the one line to change to use a different raster
source (mind the `{z}/{y}/{x}` order: Esri's path is not the usual
`{z}/{x}/{y}`).

**Measured exports supersede live estimates.** A live charge is derived from the
app's state of charge, which can lag or recalibrate mid-session (a Tesla
Supercharger receipt can be far above it). The XPENG export has the 1 Hz pack
energy and charger input, so when an export charge overlaps a live charge it
replaces it rather than being skipped at the live boundary. The charge page then
shows both figures: **Energy** (what reached the battery) and **Charger drew**
(`energy_input_kwh`, which matches the charging receipt). The export for a day
arrives T-1.

**Automatic pull from EVConduit.** If the exports are also in an EVConduit
account, paste its profile API key (the one the EVConduit integration uses) on
the Backfill tab, set the base URL and tick auto-pull. Every six hours the
importer lists `GET /api/v1/xpeng/export-files`, skips windows already recorded
(including the newest day), downloads the rest through the returned signed URL,
and imports them. Only that read-only listing is called; the signed download
needs no key. The key is stored in the config entry and can be removed from the
panel. The persisted watermark never advances past a downloadable file whose
download or import failed, and a partial page traversal (missing/repeated
cursor or the page cap) persists no boundary at all and reports the pull as
incomplete; the successful IDs are still kept so they are not downloaded again
(issue #75).

**GPS tracks for backfilled trips.** The export has no coordinates, so a
backfilled trip has no map of its own. If GPSLogger writes its database (by
default `/config/gps/gpslogger.db`), the importer attaches the car tracker's
fixes to each backfilled trip inside that trip's time window: fixes worse than
150 m are dropped, the track is kept at one point a minute, and a trip needs at
least two fixes. The car's device is picked by name (XPENG/XPG/G6) and can be
changed on the Backfill tab. Only export trips without a track are touched — a
live trip keeps the car's own GPS.

**Live data wins.** Only sessions that end before the oldest local sample are
imported. A ZIP that covers a period the recorder already saw is skipped, so a
backfilled drive can never overwrite one the car reported live — and the live
one keeps its GPS track. The export has no coordinates, so backfilled trips have
no map.

Files are moved to `imported/` after a successful parse and to `failed/` when
the archive cannot be read; every attempt is recorded in the panel with its
counts and error.

## Storage and retention

| Item | Where |
|---|---|
| Database | `/config/xpeng-cardata/<VIN>.db` (SQLite, WAL) |
| Raw samples and export archive | pruned after 730 days (configurable 30–3650) |
| Trips, charges, days | never pruned — a few hundred KB a year |

The database is inside the Home Assistant config directory, so it is included in
a normal Home Assistant backup. Keep it out of cloud sync folders if you do not
want location history synced.

Schema upgrades run in one transaction and the schema version only advances
after every required column has been verified; a failed ALTER is retried on the
next start instead of being certified, and a database written by a newer
integration version is refused without changing its metadata (issue #84).
Status and analytics use a read-only connection: they neither create the file
nor write metadata, so an active writer does not make the history look empty,
and a missing or busy store is reported as unavailable rather than as zero rows
(issue #85).

## Setting an energy rate

The Cost figures need a price per kWh. On the Overview tab, when no rate is set,
**Set an energy rate** opens a prompt (for example `0.32`). It is stored in the
config entry and the entry reloads. The request is admin-only; leave the field
blank to hide costs again. The currency starts as Home Assistant's configured
currency.

### A charge that cost something else

The rate prices every charge the same; a public or free charger did not. Open
the charge from the Charging tab or the recent list: the **Cost** card has a
field for the total paid. Enter it (0 is a free charge) and **Save cost**; leave
it empty and save to go back to the configured rate. The figure is stored on the
charge row and kept across the live rebuild (matched by charge id) and across a
ZIP replacement of the same session (issues #70, #72), and the
totals — Charging, the Overview cost KPI and the monthly report — add up each
charge's own cost where one is saved and the rate where none is. Saved totals
keep the currency they were entered in: if the rows span more than one currency
the combined total is shown as unavailable, with the per-currency sums beside
it, and unpriced charges are counted rather than silently treated as zero. The
API also carries how many entries are rate-based estimates and the kWh they
cover (issue #83). Saving is admin-only, like the rate itself.

## Turning it off

Turning recording off (the Backfill tab, or the same Configure checkbox) stops
the recorder, removes the sidebar entry and leaves every existing entity and all
recorded data alone. Re-enabling it restores the panel.

## Limits, stated plainly

1. **Backfill is a one-off import, not a sync.** The export is T-1 and arrives
   only when the owner requests it; the watched folder imports whatever is put
   there. There is no automatic download from XPENG.
2. **The app's history API is not used.** XPENG's `/flow/cv2/h5/adTripsReport/*`
   endpoints are gated behind an H5 web session; they are not part of this
   integration's auth. The local store is built from the same live channel the
   sensors use, so it needs no new credentials and cannot evict the car session.
3. **A parked car is sampled sparsely.** That is deliberate — a duty cycle of
   96 rows a day is enough to answer "how much did I drive", and a 1 Hz store
   would be a second car-sized database.
4. **No cost is invented.** Without a rate, cost figures are absent, not zero.
5. **GPS backfill is limited by the tracker's own coverage.** In the measured
   setup GPSLogger held 5 Nov–11 Dec; September and October trips stay without a
   map, and a trip outside those dates is left alone rather than given a straight
   line.
6. **The export is archived at one row per minute, not 1 Hz.** The raw month is
   ~526 MB of CSV; keeping that in SQLite would dwarf Home Assistant's database.
   The original ZIP is retained, so a question the archive cannot answer can go
   back to the file.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Panel says recording is off | `cardata_enabled` is false, or the file could not be opened (check the log for `XPENG Data recording could not start`) |
| Trips appear only after a drive ends | By design: a drive is segmented once it has been stationary long enough to be over |
| A trip map is empty | The car reported no GPS fix while the trip was sampled |
| No cost column | Set a rate from the Overview tab |
| No samples after a restart | The recorder restores its throttle from the last row; a parked car is written again at the 15-minute cadence |
