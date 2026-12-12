# XPENG Data — the local trip, charging and energy panel

The integration already receives everything the car reports. **XPENG Data** is the
durable half: a small SQLite store under the Home Assistant config directory and
a sidebar panel that turns it into trips, charging sessions, efficiency and
monthly reports — locally, with no EVConduit or other cloud in the loop.

Recording is **opt-in**. The panel lives at **Sidebar → XPENG Data** and starts
with a one-click **Turn on local recording** state; once enabled it records from
that moment on. Nothing else in the integration changes either way.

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
temperature and the four tyre pressures.

Rows are written by one background thread from a bounded queue; a slow disk drops
and counts frames rather than growing a backlog or blocking Home Assistant.

## What it derives

Trips, charges and day rollups are **rebuilt from the samples** every five
minutes for the last three days. They are not a second source of truth, so a
segmentation fix repairs history instead of needing a migration.

* **A trip** is a run of moving samples. Two runs separated by less than ten
  minutes are one drive (a red light is not the end of a trip); a trip under
  90 s or 300 m is noise. Distance uses the odometer when both ends have it,
  otherwise the sampled speed.
* **A charge** is a run of charging samples, merged across gaps up to fifteen
  minutes. A session under 0.3 kWh is a top-up blip, not a charge. Above 20 kW
  peak it is marked DC.
* **Days** are the household's local days (`hass.config.time_zone`), never UTC: a
  07:00 Sydney commute must not land on the previous day's chart.

## What is estimated, and what is not

The panel states this in the UI where it matters:

* **Trip energy is a state-of-charge estimate** — `(soc_start - soc_end) × usable
  pack kWh` — because XPENG does not report motor power to this integration. A
  charge's energy is the same estimate, cross-checked against the charger power
  the car did report; a charge that never reported power is flagged `est.`.
* **Pack health is not shown as a percentage.** State of health needs a capacity
  measurement the car does not report here. The Battery tab shows charge habits,
  AC/DC mix and range instead of an invented number.
* **GPS tracks depend on the car reporting positions.** A trip with no fix says so
  rather than drawing a straight line.

## Storage and retention

| Item | Where |
|---|---|
| Database | `/config/xpeng-cardata/<VIN>.db` (SQLite, WAL) |
| Raw samples | pruned after 730 days (configurable 30–3650) |
| Trips, charges, days | never pruned — a few hundred KB a year |

The database is inside the Home Assistant config directory, so it is included in
a normal Home Assistant backup. Keep it out of cloud sync folders if you do not
want location history synced.

## Setting an energy rate

The Cost figures need a price per kWh. On the Overview tab, when no rate is set,
**Set an energy rate** opens a prompt (for example `0.32`). It is stored in the
config entry and the entry reloads. The request is admin-only; leave the field
blank to hide costs again. The currency starts as Home Assistant's configured
currency.

## Turning it off

Turning recording off stops the recorder and leaves every existing entity alone.
The panel shows an empty state with a button to turn it back on. The same switch
is the `cardata_enabled` config-entry option.

## Limits, stated plainly

1. **No backfill.** Recording starts when the feature is first enabled. Trips
   before that are not recoverable through this panel.
2. **The app's history API is not used.** XPENG's `/flow/cv2/h5/adTripsReport/*`
   endpoints are gated behind an H5 web session; they are not part of this
   integration's auth. The local store is built from the same live channel the
   sensors use, so it needs no new credentials and cannot evict the car session.
3. **A parked car is sampled sparsely.** That is deliberate — a duty cycle of
   96 rows a day is enough to answer "how much did I drive", and a 1 Hz store
   would be a second car-sized database.
4. **No cost is invented.** Without a rate, cost figures are absent, not zero.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Panel says recording is off | `cardata_enabled` is false, or the file could not be opened (check the log for `XPENG Data recording could not start`) |
| Trips appear only after a drive ends | By design: a drive is segmented once it has been stationary long enough to be over |
| A trip map is empty | The car reported no GPS fix while the trip was sampled |
| No cost column | Set a rate from the Overview tab |
| No samples after a restart | The recorder restores its throttle from the last row; a parked car is written again at the 15-minute cadence |
