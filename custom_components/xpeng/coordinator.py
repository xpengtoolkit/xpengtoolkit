"""Data coordinator for the XPENG integration.

This coordinator is a PASSIVE data store. It does NOT override
_async_update_data or manage the MQTT connection. Instead:
- The MQTT client pushes data via set_vehicle_data() from its network thread
- The integration sets up a periodic timer to send queries
- The coordinator just holds the latest full vehicle state
"""
from __future__ import annotations

import logging
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import poll_status
from .activity import (
    ActivityTracker,
    divergences,
    facts_from_state,
    legacy_charging_code,
    moving_view,
)
from .charge_guard import with_previous_charge
from .charge_port import charge_cable_attached
from .command_policy import CommandPolicy, default_policy
from .const import DOMAIN
from .door_guard import widget_door_overlay
from .drive_evidence import (
    FixTracker,
    odometer_advanced,
    rest_motion_evidence,
    view as drive_view,
    with_previous_fix,
)
from .energy_guard import (
    charge_section,
    energy_moved,
    parked_soc_replay,
    soc_of,
    state_is_charging,
)
from .replay_guard import (
    is_replay,
    is_sentinel_odometer,
    odometer_from_state,
    odometer_from_widget,
)
from .sentinel_guard import with_previous_unreported
from .vin_descriptor import decode as decode_vin, mask_vin

_LOGGER = logging.getLogger(__name__)

# Maximum number of log entries to keep in the rolling buffer
_LOG_BUFFER_SIZE = 50

# Persisted-state store: lets sensors show their last known values after an
# HA restart WITHOUT contacting (and potentially waking) the car. The car's
# own next push overwrites this. Bumped version only on incompatible shape.
_STATE_STORE_VERSION = 1
# Debounce disk writes — vehicle data can arrive many times a minute while
# charging or driving.
_STATE_SAVE_DELAY = 30

# Parked-drain plausibility limits — reject SOC steps that carry driving energy.
_MAX_PARKED_DRAIN_RATE_PCT_PER_H = 3.0
_MAX_PARKED_DRAIN_STEP_PCT = 12.0

#: How quiet the push stream must be before the REST widget is trusted over the
#: last accepted MQTT state. One decision, two users: the merge below, and the
#: fast widget poll in ``__init__.py`` (6c-bis) that only spends a request while
#: the stream is the thing that is missing.
WIDGET_MERGE_STALE_SECONDS = 300

#: How long an odometer advance keeps counting as "the car is moving".
#: Issue #35 (2026-11-25): the parked verdict reads ``instant.drive``, and that
#: block can stop being updated while the car is driven - the frames carry only
#: charge and odometer. The odometer climbing is the evidence the verdict misses,
#: and this window is how long it is allowed to override "parked". Fifteen
#: minutes: long enough to bridge the 5-minute telemetry that report showed,
#: short enough that a car parked afterwards goes back to the sleeping-car
#: cadence quickly instead of being force-uploaded all evening.
MOTION_EVIDENCE_SECONDS = 900

# `instant.*` sections the REST widget fallback must NEVER merge. The fallback
# exists only to keep *energy* fields fresh while MQTT's push-fanout is stuck
# (see _merge_widget_state_if_mqtt_stale). Body-panel state is a different
# animal: the car pushes it reliably over MQTT whenever it is awake, and the
# REST widget reports it on a different scale (0/1 rather than the 0-100 MQTT
# uses). Merging it overwrote good MQTT positions, so a parked, asleep car
# briefly asserted `any_window_open` until the next frame or reconnect
# restored the truth (observed 2026-10-06 22:20:52 -> 22:21:08, while the
# silence watchdog was reporting state_silence=474s).
#
# Issue #32 (2026-11-16) is the other half of that: "the car pushes it
# reliably while awake" is exactly why the lock and trunk go stale. The car
# stops pushing *before* it locks on walk-away, so the last `door` block it
# sent says "unlocked"/"open" for hours, and no later frame corrects it. The
# two plain states in that section therefore may come from the widget once the
# section itself is stale - see door_guard.py for which values are believed.
_REST_MERGE_EXCLUDED_SECTIONS = frozenset(
    {"window", "door", "ext", "trunkPower"}
)

#: The charge subsystem's ``service_type``. Its command responses carry the
#: ``instant.charge`` fields themselves (measured on a live car 2026-10-13), so
#: the acknowledgement of e.g. ``set_charge_limit`` is also the confirmation
#: that the limit moved - see ``_merge_command_state``.
CHARGE_SERVICE_TYPE = 4

#: The seat subsystem's ``service_type``, and the same story one section over: every
#: ``service_type 30`` message carries a flat seat snapshot in its ``msg_content``
#: (measured 2026-10-14 - see ``docs/SEAT_COMMANDS.md``), whose keys are exactly the ones
#: ``instant.seat`` holds. Until this was merged, those messages were logged and dropped,
#: so a seat switched on from XPENG's app kept reading ``Off`` in Home Assistant and
#: could not be switched off again: the select saw no change, and re-picking ``Off`` is
#: not a change. That is the bug reported on 0.4.31.
SEAT_SERVICE_TYPE = 30

#: Which ``instant`` section a command response's keys belong in, by service type. The
#: response is a status report, not an echo of the request, so its keys land in the same
#: place the sensors read.
COMMAND_STATE_SECTIONS = {
    3: "hvac",  # Climate replies carry the measured HVAC snapshot, not an echo.
    CHARGE_SERVICE_TYPE: "charge",
    SEAT_SERVICE_TYPE: "seat",
    9: "door",  # Lock/trunk replies contain the measured door snapshot.
    12: "window",
    31: "steerWheel",  # Steering heat reply, observed alongside app readback.
    33: "protectMode",  # Pet mode: 0=off, 1=checking, 2=on.
}

#: How often the MQTT listener may fire its event and refresh entities, in seconds.
#: Every message still lands in the counter and the rolling log; this bounds only the
#: expensive half, so that pointing the listener at a firehose degrades the diagnostics
#: instead of Home Assistant - see ``set_listener_message``.
LISTENER_UPDATE_INTERVAL = 1.0


class XPengDataCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Passive coordinator that stores vehicle data pushed from MQTT."""

    def __init__(
        self,
        hass: HomeAssistant,
        vin: str,
        command_policy: CommandPolicy | None = None,
    ) -> None:
        """Initialize the coordinator (no update_interval — push only)."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"XPENG {vin}",
            # No update_interval: we are push-based, not poll-based
        )
        self.vin = vin
        # What this entry is allowed to do to the car (command_policy.py). It
        # lives here because every command entity already holds a coordinator,
        # and an entity command method needs the policy without having to know
        # its own config entry id. Rebuilt from the entry's options on every
        # reload, so a mode change takes effect with the reload it triggers.
        self.command_policy = command_policy or default_policy()
        # What the pollers are doing, for the polling-status sensors. Never
        # pushed through async_set_updated_data: that would present diagnostics
        # as a fresh reading to the REST-merge and staleness logic, and a 60s
        # tick would wake every entity for a number none of them use.
        self.poll_status: dict[str, Any] = {}
        #: What the car is doing, as one explicit state (issue #51, step 1),
        #: and the motion evidence the views read (step 2: last_motion_at and
        #: last_odometer_advance_at are held here). The state itself is still
        #: shadow: shown on a diagnostic sensor and logged where it disagrees
        #: with vehicle_parked / is_charging / motion_evidence_recent, but
        #: nothing reads it to decide anything yet.
        self.activity = ActivityTracker()
        self.activity_divergence: list[str] = []
        self._last_full_data: dict[str, Any] | None = None
        #: Set by the integration to the MQTT client's ``adopt_state``. The REST
        #: fallback merge is the fresher value while the push stream is wedged,
        #: but it is invisible to the MQTT client's own partial-merge baseline -
        #: so without this the next charge-less partial re-broadcasts the
        #: pre-merge snapshot and undoes the merge (measured 2026-10-23: the
        #: sensor flipped 49/50 for an hour; see energy_guard.py).
        self._baseline_sink: Callable[[dict[str, Any]], None] | None = None
        #: Highest odometer ever accepted from either source. ``total_mileage``
        #: only increases, so a state below this is a replay of an older
        #: snapshot - see replay_guard.py for the live measurement that made
        #: this necessary (2026-10-21: a wedged fanout replayed the pre-drive
        #: state for 2.5h and overwrote the REST fallback's fresher values).
        self.max_odometer: float | None = None
        #: Epoch until which an external charger says a session may be running.
        self._charging_hint_until: float = 0.0
        self.credential_timestamp: datetime | None = None
        # When a token + tenant pair was last *installed* — i.e. a renewal — as
        # opposed to credential_timestamp above, which moves every
        # mqtt_refresh_interval because the broker's short-lived credentials are
        # re-minted. Populated from entry data (CONF_LAST_RENEWAL) so it survives a
        # restart, and read by the last-renewal sensor.
        self.last_renewal: datetime | None = None
        self.last_data_timestamp: datetime | None = None
        #: The last accepted MQTT frame as a *frame* rather than as state: when it
        #: arrived, what shape it had, how big it was, and the vehicle mode it
        #: carried. The parked-drain analysis reads these to tell a wake (a full
        #: state after a quiet gap) from the chatter of a car that is already
        #: awake. ``frame_seq`` lets a listener tell a fresh frame from a second
        #: notification for the same one.
        self.frame_seq: int = 0
        #: Whether the last accepted frame carried its own drive block; the
        #: local recorder clears the inherited drive fields when it did not.
        self.last_frame_has_drive_data: bool = True
        self.last_frame_at: float | None = None
        self.last_frame_kind: str | None = None
        self.last_frame_bytes: int | None = None
        self.last_frame_mode: float | None = None
        #: When the last *full* state arrived. Kept apart from last_frame_at
        #: because partials arrive between full states (a sleeping car answers a
        #: query with one every 15 minutes), and the park analysis measures the
        #: quiet gap from the last full state.
        self.last_full_at: float | None = None
        #: When a query was last answered with a stub. A sleeping car gives one,
        #: so a full state after it is a wake even if little time passed.
        self.last_stub_at: float | None = None
        self.last_frame_since_stub: float | None = None
        # Distinct from last_data_timestamp: only bumped when a message
        # actually carried fresh charge/odometer data, not just any MQTT
        # traffic (partial pings for door/window/ext must not mask staleness
        # of the energy fields — see _merge_widget_state_if_mqtt_stale).
        # And only when that data *moved*: a fan-out replaying the same full
        # snapshot is not freshness either, and treating it as such keeps the
        # REST fallback shut for as long as the wedge lasts (issue #34, see
        # energy_guard.energy_moved).
        self.last_energy_data_timestamp: datetime | None = None
        #: When the ``door`` section was last actually refreshed by something
        #: that carried it: a push with a non-empty ``instant.door``, a
        #: service-9 (lock/trunk) acknowledgement, or the widget fallback below.
        #: Not ``last_data_timestamp``: a partial frame without a door block
        #: moves that clock while the lock state stays hours old (issue #32),
        #: which is why the lock and trunk expose this one's age instead.
        self.door_data_timestamp: datetime | None = None
        #: When the REST fallback last found its widget *behind* what we hold
        #: (issue #34, 2026-11-27). Nothing in the fallback can recover from
        #: that - the cloud's own snapshot is older than ours - so it is
        #: evidence for the watchdog's bounded cloud-stall escalation instead.
        self.last_widget_behind_at: float = 0.0
        #: When the REST-fallback widget merge was last adopted. Not
        #: ``last_data_timestamp``: that clock stays MQTT-only on purpose (the
        #: silence watchdog reads it), but the local recorder needs to know a
        #: merge is fresh even after a day of a silent push fanout (#54).
        self.last_rest_merge_at: float = 0.0
        #: The last position that was actually a GPS fix, and how old it is.
        #: ``interval.drive.coordValid`` says whether a frame's coordinates are a
        #: current fix or the car's last known position; see drive_evidence.py.
        #: The tracker (and the raw latitude/longitude sensors) read this rather
        #: than publishing whatever coordinates arrived.
        self.gps_fix: FixTracker = FixTracker()
        # True while the only state we hold was restored from disk (no live
        # push received yet this session).
        self.state_is_restored: bool = False
        self._state_store: Store = Store(
            hass, _STATE_STORE_VERSION, f"{DOMAIN}_state_{vin}"
        )
        # REST API polled data
        self._rest_data: dict[str, Any] = {}
        self.vehicle_image_url: str | None = None
        # The whole `vehicleAppearance` block, not just the picture we picked.
        # The official app renders the car's own trim (wheels, colour) and this
        # entity cannot always match it; keeping the raw block is what makes the
        # difference diagnosable instead of guesswork - it goes into snapshots.
        self.vehicle_appearance: dict[str, Any] = {}
        self.xos_version: str | None = None
        self.vehicle_type_code: str | None = None
        # Manufacturer self-reported identity, from the v2/myVehicles response.
        # This is the AUTHORITATIVE source for series/trim — a XPENG VIN does
        # not encode trim, battery or drivetrain (see vin_descriptor.py).
        self.series_name: str | None = None
        self.series_code: str | None = None
        self.vehicle_type_name: str | None = None
        self.nick_name: str | None = None
        self.diagram_version: Any = None
        # Offline VIN decode: model family, model year, plant, check digit.
        # Computed once here — none of it needs the car or the cloud, so it is
        # available even before the first REST poll or MQTT frame.
        try:
            self.vin_info: Any = decode_vin(vin)
            _LOGGER.debug(
                "VIN decode %s -> %s (MY%s, plant %s, check digit %s)",
                mask_vin(vin),
                self.vin_info.display_name,
                self.vin_info.model_year,
                self.vin_info.plant,
                self.vin_info.check_digit_valid,
            )
            if self.vin_info.warnings:
                _LOGGER.debug("VIN decode notes: %s", list(self.vin_info.warnings))
        except Exception:  # pragma: no cover — decoding must never break setup
            _LOGGER.warning("VIN decode failed for %s", mask_vin(vin), exc_info=True)
            self.vin_info = None
        # Maintenance data
        self.maintenance_data: dict[str, Any] | None = None
        # X-Combo scenes
        self.xcombos: list[dict[str, Any]] | None = None
        # Energy report
        self.energy_report: dict[str, Any] | None = None
        # Weather at vehicle location (assistant service)
        self.weather: dict[str, Any] | None = None
        # REST supplementary state
        self.remote_capabilities: Any = None
        self.vehicle_hardware: dict[str, bool] = {}
        self.vehicle_local_config: dict[str, bool] = {}
        self.vehicle_extension: dict[str, Any] | None = None
        # OTA data
        self.ota_upgrade_info: dict[str, Any] | None = None
        self.ota_auto_upgrade_status: dict[str, Any] | None = None
        self.ota_version_info: dict[str, Any] | None = None
        # Last seen non-zero upgradeId — used to detect new campaign enrolment
        self._last_seen_upgrade_id: int | None = None
        # Beta
        self.beta_popup: dict[str, Any] | None = None
        # Left-comfort preon countdown (seconds remaining; 0 = inactive)
        self.left_comfort_preon_seconds: int | None = None
        # HVAC scheduled appointments (from /v5/appointments/aircondition/list)
        self.hvac_schedules: list[dict[str, Any]] = []
        self.hvac_next_start_time: str | None = None
        # CDU identity (from vehicleCdu in v2/myVehicles response)
        self.cdu_id: str | None = None
        self.cdu_a_or_b_flag: int | None = None
        self.cdu_parts_no_eight2ten: str | None = None
        # TBox SIM ICCID — not available via app-tier API; set from a
        # manual config option (read on-device via *#9925*131#* / getprop).
        self.iccid: str | None = None
        # MQTT Listener data
        self.listener_last_topic: str | None = None
        self.listener_last_payload: str | None = None
        self.listener_last_timestamp: datetime | None = None
        self.listener_message_count: int = 0
        # Monotonic stamp of the last listener event/refresh, so a burst costs one.
        self._last_listener_update: float = 0.0
        self.listener_discovery_results: dict[str, dict[str, Any]] = {}
        self.listener_accepted_topics: list[str] = []
        self.listener_rejected_topics: list[str] = []
        # Rolling log buffer for live log screen
        self.listener_log: deque[str] = deque(maxlen=_LOG_BUFFER_SIZE)
        # Push notifications (msg_type=3 + REST poll)
        self.notifications: deque[dict[str, Any]] = deque(maxlen=_LOG_BUFFER_SIZE)
        self.notification_count: int = 0
        # Track seen REST notification IDs to detect new ones on each poll
        self._seen_rest_notification_ids: set[str] = set()
        self._rest_notifications_primed: bool = False
        # Command feedback (service_type != 19 responses)
        self.command_feedbacks: deque[dict[str, Any]] = deque(maxlen=10)
        self.last_command_feedback: dict[str, Any] | None = None
        self.command_feedback_count: int = 0

        # --- Parked consumption estimate (vampire drain while parked & idle) ---
        # Usable pack size for the SOC%→kWh conversion; overridden from options
        # by __init__.py after construction.
        self.usable_battery_kwh: float = 87.5
        # SOC (%) and time of the last sample taken while parked & not charging.
        # Cleared whenever the car drives or charges so those SOC changes are
        # never attributed to parked drain.
        self._parked_ref_soc: float | None = None
        self._parked_ref_time: datetime | None = None
        self._widget_soc_logged: bool = False
        #: Last SOC and range the REST widget reported, and when: a rise while
        #: the car is not known to be charging is evidence that it is.
        self._last_widget_soc: float | None = None
        self._last_widget_soc_at: float = 0.0
        self._last_widget_range: float | None = None
        self._last_widget_range_at: float = 0.0
        # Accumulators for the current local day (in Home Assistant's configured
        # timezone, not the process-local one - issue #86).
        self._configured_time_zone = getattr(
            getattr(hass, "config", None), "time_zone", None
        )
        _today = self._local_today()
        self.parked_consumption_day: date | None = _today
        self.parked_consumption_kwh: float = 0.0
        self.parked_soc_drop_pct: float = 0.0
        self.parked_consumption_yesterday_kwh: float | None = None
        self.parked_consumption_last_reset: datetime | None = self._day_start(_today)

    async def async_load_cached(self) -> None:
        """Restore the last vehicle state persisted before the last shutdown.

        Called once during setup, before entities are added. This does NOT
        touch the car — it just means sensors show their last known values
        instead of "unknown" after a restart while the car is asleep. Any
        live MQTT push (or REST widget merge) immediately supersedes it.
        """
        try:
            stored = await self._state_store.async_load()
        except Exception:
            _LOGGER.warning("Failed to load cached vehicle state", exc_info=True)
            return
        if not stored or not isinstance(stored, dict):
            return
        pc = stored.get("parked_consumption")
        if isinstance(pc, dict):
            self._restore_parked_consumption(pc)
        data = stored.get("data")
        if not isinstance(data, dict):
            return
        # A cache written before the -1 was filtered (issue #24) can hold the
        # placeholder as the only value on record. Nothing real is left to carry
        # forward, so the key is dropped and the entity reads unknown until the
        # car reports, rather than showing -1 % for a parked car at startup.
        data = with_previous_charge(data, None)
        self._last_full_data = data
        self.data = data
        # The restored odometer is a real floor: any push below it is a replay of
        # a snapshot older than the one this install already knew about.
        self.max_odometer = odometer_from_state(data)
        self.state_is_restored = True
        try:
            self.activity.restore(self._activity_facts(data))
        except Exception:  # noqa: BLE001 - a diagnostic must not break setup
            _LOGGER.debug("Activity restore failed", exc_info=True)
        ts = stored.get("ts")
        if ts:
            try:
                self.last_data_timestamp = datetime.fromisoformat(ts)
            except ValueError:
                self.last_data_timestamp = None
        # Seed the fix tracker from the restored state. When the cache carries a
        # timestamp, the fix is exactly that old; without one the position is
        # known but its age is not, which the tracker reports as None rather
        # than pretending it is fresh.
        self.gps_fix.observe(
            data,
            self.last_data_timestamp.timestamp() if self.last_data_timestamp else None,
        )
        _LOGGER.info(
            "Restored cached vehicle state from %s (car not contacted)", ts,
        )

    @callback
    def _persist_state(self) -> None:
        """Queue a debounced write of the current full state to disk."""
        self._state_store.async_delay_save(
            lambda: {
                "data": self._last_full_data,
                "ts": (
                    self.last_data_timestamp.isoformat()
                    if self.last_data_timestamp
                    else None
                ),
                "parked_consumption": {
                    "day": (
                        self.parked_consumption_day.isoformat()
                        if self.parked_consumption_day
                        else None
                    ),
                    "kwh": round(self.parked_consumption_kwh, 4),
                    "soc_drop": round(self.parked_soc_drop_pct, 3),
                    "yesterday": self.parked_consumption_yesterday_kwh,
                    # Deliberately NOT persisting the SOC reference — a restored
                    # ref could be pre-drive while the first post-restart sample
                    # is post-drive, and the whole delta would be miscounted as
                    # parked drain. Re-seed from the first fresh sample instead.
                },
            },
            _STATE_SAVE_DELAY,
        )

    def set_baseline_sink(
        self, sink: Callable[[dict[str, Any]], None] | None
    ) -> None:
        """Point the coordinator at the MQTT client's partial-merge baseline.

        The fallback merge below replaces the energy fields with fresher ones;
        unless the client's own baseline learns that, the next charge-less
        partial re-broadcasts the pre-merge snapshot over it.
        """
        self._baseline_sink = sink

    def parked_energy_replay(self, data: Any) -> bool:
        """Whether ``data`` is a snapshot from before a parked car's drain.

        A parked, idle, unplugged car's state of charge cannot rise, so a pushed
        state whose SOC is more than a rounding step above the value already held
        is an older snapshot the wedged fan-out is resending - see
        energy_guard.parked_soc_replay. Charging and a plugged-in cable are the
        two legitimate reasons for a rise, so the candidate's own charge signals
        count too. This is the energy-side companion to the odometer replay
        check: while a car is parked its odometer does not move, which leaves
        that guard with no signal and this one with the only one available.
        """
        if self.state_is_restored:
            # The cache is not a measurement of "now": a car can charge while
            # Home Assistant is down, so the first live state after a restart
            # must not be refused as a replay of the restored one.
            return False
        return parked_soc_replay(
            data,
            self._last_full_data,
            parked=self.vehicle_parked,
            # A charger that has told us a session is running counts too: this
            # car can take minutes to admit it is charging, and those minutes
            # are exactly when its SOC starts to climb.
            charging=(
                self.is_charging
                or self.external_charging_hint
                or state_is_charging(data)
            ),
            # Issue #23: a scheduled session that begins and ends between two
            # live frames never shows up as charging in either, so the cable is
            # the only remaining evidence that a rise was real. Read from the
            # candidate - the frame that just woke the car - because the held
            # one cannot answer it (see parked_soc_replay). ``charge_cable_attached``
            # rather than ``charge_cable_state``: this wants positive evidence,
            # and the tri-state refusal of the latter would leave the armed-plan
            # case in #23 answering None, i.e. still refused.
            plugged_in=charge_cable_attached(charge_section(data)),
        )

    def set_vehicle_data(self, data: dict[str, Any]) -> bool:
        """Receive full vehicle state from the MQTT thread.

        This is called via hass.loop.call_soon_threadsafe from the MQTT
        network thread, so it runs on the HA event loop.

        Returns False when the state is a replay of an older snapshot, in which
        case nothing is stored. The MQTT client uses that verdict to keep the
        message out of the "data arrived" clock, so a wedged fanout that only
        replays an old state still ages towards the watchdog's force-upload.
        """
        has_fresh_energy_data = data.pop("has_fresh_energy_data", False)
        has_door_data = data.pop("has_door_data", False)
        # Frame facts, not state: popped here so they never reach the persisted
        # state or the MQTT client's partial-merge baseline.
        frame_kind = data.pop("frame_kind", None)
        frame_bytes = data.pop("frame_bytes", None)
        frame_mode = data.pop("frame_mode", None)
        # Absent means the frame is treated as carrying a drive block; MQTT
        # partials without their own drive block send False.
        has_drive_data = data.pop("has_drive_data", True)
        # Whether this frame changed the interval drive block (speed, position).
        # Only the activity state reads it; absent means no.
        has_interval_drive = data.pop("has_interval_drive", False)
        # Whether THIS frame carried its own complete current GPS pair
        # (issue #76). None means an older caller/test; a partial without its
        # own interval drive block did not report a position either.
        has_fresh_position = data.pop("has_fresh_position", None)
        if has_fresh_position is None and frame_kind == "partial":
            has_fresh_position = bool(has_interval_drive)
        # For the local recorder: a sample of this frame may carry speed/gear
        # only when the frame itself (or a state it replaced) reported them
        # (#54). A partial without a drive block has nothing to say about them.
        self.last_frame_has_drive_data = has_drive_data
        # Held before anything below replaces it: whether this frame moved an
        # energy value is decided against the state it is replacing.
        previous = self._last_full_data
        odometer = odometer_from_state(data)
        if is_replay(odometer, self.max_odometer):
            _LOGGER.warning(
                "Ignoring a replayed vehicle state: odometer %s km is behind the "
                "%s km already held (%s) — the push fanout is resending an older "
                "snapshot; keeping the newer data",
                odometer, self.max_odometer,
                "from the REST fallback" if self._rest_data else "from an earlier push",
            )
            return False
        if self.parked_energy_replay(data):
            _LOGGER.warning(
                "Ignoring a vehicle state from the push fanout: SOC %s%% is above "
                "the %s%% already held while the car is parked and not charging "
                "— it is a snapshot from before the drain; keeping the newer data",
                soc_of(data), soc_of(self._last_full_data),
            )
            return False
        if odometer is not None:
            self.max_odometer = max(self.max_odometer or odometer, odometer)
        # A frame that admits its coordinates are not a current fix
        # (`coordValid` false) must not move the car on the map. Carry the last
        # valid position forward, or drop the coordinates when there is none.
        data = with_previous_fix(data, self._last_full_data)
        # Issue #24: a parked car's frame can carry the cloud's "no data" -1 for
        # the state of charge (and the charge rate) while its range in the same
        # frame is valid, so publishing it drew the battery at -1 % and kept it
        # in the recorder. Carry the last real readings forward; see
        # charge_guard.py. Done before the state is stored, so nothing
        # downstream - parked drain, TeslaMate, the recorder - ever sees the -1.
        data = with_previous_charge(data, self._last_full_data)
        self._last_full_data = data
        frame_now = time.time()
        stub_at = getattr(self, "last_stub_at", None)
        self.last_frame_since_stub = (
            (frame_now - stub_at) if stub_at else None
        )
        # Only a full state spends the stub. A wake arrives as a short ack
        # (partial) about a second before the full state; clearing the marker on
        # that ack would throw away the proof that the car was asleep until now.
        if frame_kind == "full":
            self.last_stub_at = None
        # getattr: test doubles build the coordinator with object.__new__ and
        # never run __init__.
        self.frame_seq = int(getattr(self, "frame_seq", 0) or 0) + 1
        self.last_frame_at = frame_now
        self.last_frame_kind = frame_kind
        if frame_kind == "full":
            self.last_full_at = frame_now
        try:
            self.last_frame_bytes = int(frame_bytes) if frame_bytes is not None else None
        except (TypeError, ValueError):
            self.last_frame_bytes = None
        self.last_frame_mode = frame_mode
        self.last_data_timestamp = datetime.now(timezone.utc)
        self.gps_fix.observe(data, self.last_data_timestamp.timestamp(),
                             position_reported=has_fresh_position)
        # Before _update_parked_consumption, which reads vehicle_parked; and
        # before the entities are notified, so a transition is logged with the
        # evidence that caused it (issue #3 diagnostics).
        self.note_drive_evidence(data, allow_clear=has_drive_data)
        advanced = odometer_advanced(previous, data)
        if advanced:
            # Issue #35: the odometer moved, so the car is moving - whatever the
            # drive block, which may be hours old, still claims. Set after
            # note_drive_evidence so a "P" in that stale block cannot clear it.
            self._activity_tracker().note_odometer_advance(time.time())
        if has_fresh_energy_data and energy_moved(data, previous):
            # A repeated full snapshot is the fan-out replaying itself, not the
            # car reporting: do not let it hold the fallback gate shut (#34).
            self.last_energy_data_timestamp = self.last_data_timestamp
        if has_door_data:
            self.door_data_timestamp = self.last_data_timestamp
        self.state_is_restored = False
        try:
            self.activity.observe_frame(
                frame_now,
                frame_kind,
                self._activity_facts(
                    data,
                    drive_reported=has_drive_data,
                    interval_reported=has_interval_drive,
                    odometer_advanced=advanced,
                ),
            )
        except Exception:  # noqa: BLE001 - a diagnostic must not break ingest
            _LOGGER.debug("Activity frame observation failed", exc_info=True)
        # Update the parked-drain estimate before notifying entities (reads the
        # freshly-set _last_full_data via vehicle_parked / is_charging).
        self._update_parked_consumption(data)
        # async_set_updated_data notifies all listening entities
        self.async_set_updated_data(data)
        self._persist_state()
        self.update_activity(frame_now)
        _LOGGER.debug("Coordinator updated with fresh vehicle data")
        return True

    def set_credential_timestamp(self) -> None:
        """Record when credentials were last set/refreshed."""
        self.credential_timestamp = datetime.now(timezone.utc)

    def set_last_renewal(self, epoch: Any) -> None:
        """Record when a token + tenant pair was last installed.

        Takes the raw entry-data value: epoch seconds written by whatever path
        installed the pair, or ``None``/"" on an entry that predates the key (or was
        never renewed). An unparseable value becomes ``None`` rather than raising -
        a diagnostic entity must not be able to fail entry setup.
        """
        try:
            self.last_renewal = (
                datetime.fromtimestamp(float(epoch), tz=timezone.utc)
                if epoch not in (None, "")
                else None
            )
        except (TypeError, ValueError):
            self.last_renewal = None

    def note_stub_answer(self) -> None:
        """Record that the car answered a query with nothing new (asleep)."""
        self.last_stub_at = time.time()

    # ------------------------------------------------------------------
    # Vehicle activity (issue #51, step 1: shadow only)
    # ------------------------------------------------------------------
    @staticmethod
    def _activity_facts(
        data: Any,
        drive_reported: bool = True,
        interval_reported: bool = False,
        odometer_advanced: bool = False,
    ):
        return facts_from_state(
            data,
            drive_view=drive_view,
            is_charging=state_is_charging,
            drive_reported=drive_reported,
            interval_reported=interval_reported,
            odometer_advanced=odometer_advanced,
        )

    @callback
    def note_activity_stub(self) -> None:
        """A request was answered with a stub. Event loop only."""
        self.activity.observe_stub(time.time())
        self.update_activity()

    @callback
    def note_activity_request(self, force: bool) -> None:
        """A state request was sent. Event loop only."""
        self.activity.observe_request(time.time(), force)
        self.update_activity()

    @callback
    def update_activity(self, now: float | None = None) -> None:
        """Re-derive the activity state; log a change, and a disagreement.

        Never raises: this runs inside ingest and the timers, and the state is
        still only a diagnostic (the views read the evidence, not the state).
        """
        try:
            now = time.time() if now is None else now
            tracker = self.activity
            change = tracker.evaluate(now)
            if change is not None:
                _LOGGER.info(
                    "Activity: %s -> %s (%s: %s)",
                    change.previous or "unknown",
                    change.state or "unknown",
                    change.code,
                    change.reason,
                )
            parked = self.vehicle_parked
            charging = self.is_charging
            found = divergences(
                tracker.state,
                legacy_moving=moving_view(parked, tracker.motion_recent(now)),
                legacy_charging=charging,
                code=tracker.code,
                legacy_moving_code=tracker.moving_code(now, parked),
                legacy_charging_code=legacy_charging_code(
                    charging, self._last_full_data
                ),
            )
            if found != self.activity_divergence:
                if found:
                    _LOGGER.info(
                        "Activity differs from the current views: %s "
                        "(activity %s since %.0fs: %s)",
                        "; ".join(found),
                        tracker.state,
                        now - tracker.since,
                        tracker.reason,
                    )
                elif self.activity_divergence:
                    _LOGGER.info(
                        "Activity agrees with the current views again (%s)",
                        tracker.state,
                    )
                self.activity_divergence = found
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Activity update failed", exc_info=True)

    def set_poll_status(self, **fields: Any) -> None:
        """Record what the pollers are doing.

        A merge, not a replacement: each timer knows only its own schedule and
        updates its own keys, so replacing the dict would erase what the other
        two just reported. Nothing is notified — the polling sensors poll.
        """
        self.poll_status.update(fields)

    # ------------------------------------------------------------------
    # Parked consumption estimate
    # ------------------------------------------------------------------
    def _local_timezone(self):
        """Home Assistant's configured IANA timezone (issue #86).

        The process timezone can differ from, or have different DST rules than,
        the household timezone Home Assistant is configured with. Falls back to
        UTC when no configuration is available (a bare test double), never to
        the process-local offset.
        """
        name = getattr(
            getattr(getattr(self, "hass", None), "config", None),
            "time_zone",
            None,
        ) or getattr(self, "_configured_time_zone", None)
        if name:
            try:
                return ZoneInfo(str(name))
            except (ZoneInfoNotFoundError, ValueError, OSError):
                pass
        return timezone.utc

    def _local_today(self) -> date:
        """Today's date in the configured timezone."""
        return datetime.now(self._local_timezone()).date()

    def _day_start(self, day: date) -> datetime:
        """Midnight of ``day`` in Home Assistant's configured timezone.

        A ZoneInfo midnight carries the historical offset for that specific
        date, so a DST transition later that day cannot move it by an hour
        (issue #86).
        """
        return datetime(day.year, day.month, day.day, tzinfo=self._local_timezone())

    @callback
    def reset_parked_consumption_daily(self, *_: Any) -> bool:
        """Roll the parked-consumption accumulator over to a new local day.

        Idempotent — safe to call from both the midnight timer and the
        per-push guard. Returns True only when a rollover actually happened.
        """
        today = self._local_today()
        if self.parked_consumption_day == today:
            return False
        if self.parked_consumption_day is not None:
            self.parked_consumption_yesterday_kwh = round(
                self.parked_consumption_kwh, 3
            )
        self.parked_consumption_kwh = 0.0
        self.parked_soc_drop_pct = 0.0
        self.parked_consumption_day = today
        self.parked_consumption_last_reset = self._day_start(today)
        self._persist_state()
        _LOGGER.debug("Parked consumption accumulator reset for %s", today)
        return True

    def _restore_parked_consumption(self, pc: dict[str, Any]) -> None:
        """Restore the accumulator from the persisted state store."""
        day: date | None = None
        if pc.get("day"):
            try:
                day = date.fromisoformat(pc["day"])
            except (ValueError, TypeError):
                day = None
        today = self._local_today()
        if day == today:
            self.parked_consumption_day = day
            self.parked_consumption_kwh = float(pc.get("kwh") or 0.0)
            self.parked_soc_drop_pct = float(pc.get("soc_drop") or 0.0)
            self.parked_consumption_yesterday_kwh = pc.get("yesterday")
            self.parked_consumption_last_reset = self._day_start(day)
        elif day == today - timedelta(days=1):
            # HA was down since yesterday — carry yesterday's total forward.
            self.parked_consumption_yesterday_kwh = round(
                float(pc.get("kwh") or 0.0), 3
            )
            self.parked_consumption_day = today
            self.parked_consumption_last_reset = self._day_start(today)
        # Anything older is stale — keep the fresh defaults from __init__.

    def _update_parked_consumption(self, data: dict[str, Any]) -> None:
        """Accumulate estimated energy drained while parked and not charging.

        SOC is only reported to whole percent, so this is a coarse estimate:
        each observed 1% drop while parked & idle is converted to kWh via
        ``usable_battery_kwh``. Charging / driving clears the reference so
        only genuine standby drain is counted. Resets at local midnight.
        """
        try:
            soc: float | None = float(
                data["msg_content"]["instant"]["charge"]["battery_soc"]
            )
        except (KeyError, TypeError, ValueError):
            soc = None
        parked = self.vehicle_parked
        if parked is None and soc is None:
            # Stub frame with neither a drive block nor an SOC — tells us
            # nothing. Don't disturb the reference (a widget sample may have
            # just set it).
            return
        self._accumulate_parked_soc(
            soc,
            parked=parked,
            charging=self.is_charging,
            source="mqtt",
        )

    def observe_widget_soc(self, widget: dict[str, Any]) -> None:
        """Feed the parked-drain estimate from the REST widget poll.

        XPENG's MQTT push-fanout stalls for hours at a time, so the widget
        REST poll is often the only live SOC we get. Consume it here directly,
        independent of the widget→MQTT merge's staleness gate.

        The widget ``charge`` block only carries ``battery_soc`` plus port
        statuses — no ``charging_state``/``power``, and there's no ``drive``
        block or ``ext.vehicleMode``. So we can't tell driving or charging
        apart from the widget alone. That's fine: ``_accumulate_parked_soc``
        only ever *adds* on a downward step and just re-baselines on an upward
        step, so an active charge can't inflate the total. For the
        driving/parked split we defer to the MQTT-derived ``vehicle_parked``
        when it is decisive, and otherwise assume parked.
        """
        if not isinstance(widget, dict):
            return
        charge = widget.get("charge") if isinstance(widget.get("charge"), dict) else {}
        try:
            door = widget.get("door") if isinstance(widget.get("door"), dict) else {}
            hvac = widget.get("hvac") if isinstance(widget.get("hvac"), dict) else {}
            lock = door.get("driver_door_lock_st")
            hvac_on = hvac.get("hvac_on")
            try:
                widget_soc: float | None = float(charge.get("battery_soc"))
            except (TypeError, ValueError):
                widget_soc = None
            self.activity.observe_widget(
                time.time(),
                soc=widget_soc if widget_soc is not None and widget_soc >= 0 else None,
                locked=None if lock in (None, -1) else lock != 0,
                hvac_on=None if hvac_on in (None, -1) else hvac_on == 1,
            )
            self.update_activity()
        except Exception:  # noqa: BLE001 - a diagnostic must not break the poll
            pass
        try:
            soc: float | None = float(charge.get("battery_soc"))
        except (TypeError, ValueError):
            soc = None
        if not self._widget_soc_logged:
            self._widget_soc_logged = True
            _LOGGER.info(
                "Widget SOC probe: battery_soc=%r charge_keys=%s",
                charge.get("battery_soc"),
                sorted(charge.keys()),
            )
        # Respect an explicit "driving" signal from the last real MQTT state;
        # otherwise treat the sample as parked.
        parked = False if self.vehicle_parked is False else True
        evidence = self._widget_range_rise(widget)
        if soc is not None:
            # Compare with the newest SOC known, the car's own full state
            # included, not only the previous widget sample: that may be hours
            # old while the push stream was live.
            previous = self._last_widget_soc
            held_at = self.last_energy_data_timestamp
            held_at = held_at.timestamp() if held_at is not None else 0.0
            if held_at > self._last_widget_soc_at:
                try:
                    previous = float(
                        self._last_full_data["msg_content"]["instant"]["charge"][
                            "battery_soc"
                        ]
                    )
                except (KeyError, TypeError, ValueError):
                    pass
            self._last_widget_soc, self._last_widget_soc_at = soc, time.time()
            if previous is not None and soc > previous:
                evidence = f"battery {previous:.0f}% -> {soc:.0f}%"
        if evidence and parked and not self.is_charging:
            # A parked car does not gain charge by itself, and a charging car
            # often pushes nothing when the session starts: the widget is then
            # the only sign of it. The car is awake while it charges, so
            # asking it for a full state wakes nothing.
            _LOGGER.info(
                "REST widget shows the battery gaining charge (%s) while the "
                "car is not known to be charging — asking for a full state",
                evidence,
            )
            callback = getattr(self, "on_charge_evidence", None)
            if callback is not None:
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Charge-evidence callback failed", exc_info=True)
        if soc is None:
            return
        self._accumulate_parked_soc(
            soc, parked=parked, charging=False, source="widget"
        )

    # Range is reported to the km, about five times finer than SOC to the
    # percent, so a charge shows in it minutes before the SOC ticks over.
    # Only a small step between two close samples counts: a car that wakes
    # after parking recalculates its range by 5-40 km at once.
    WIDGET_RANGE_MAX_STEP_KM = 3.0
    WIDGET_RANGE_MAX_GAP_SECONDS = 600.0

    def _widget_range_rise(self, widget: dict[str, Any]) -> str | None:
        """A small range gain since the previous widget sample, described, or None."""
        odometer = widget.get("odometer")
        try:
            rng = float(odometer.get("avalible_driving_distance"))
        except (AttributeError, TypeError, ValueError):
            return None
        now = time.time()
        previous, previous_at = self._last_widget_range, self._last_widget_range_at
        self._last_widget_range, self._last_widget_range_at = rng, now
        held_at = self.last_energy_data_timestamp
        held_at = held_at.timestamp() if held_at is not None else 0.0
        if (
            previous is None
            or now - previous_at > self.WIDGET_RANGE_MAX_GAP_SECONDS
            # The car's own full state came in between: the widget's rounded
            # figure is not comparable with it, so start again from here.
            or held_at > previous_at
        ):
            return None
        if 0 < rng - previous <= self.WIDGET_RANGE_MAX_STEP_KM:
            return f"range {previous:.0f} -> {rng:.0f} km"
        return None

    def _accumulate_parked_soc(
        self,
        soc: float | None,
        *,
        parked: bool | None,
        charging: bool,
        source: str,
    ) -> None:
        """Shared core: fold one SOC observation into the daily accumulator.

        SOC is only reported to whole percent, so this is a coarse estimate —
        each observed 1% drop while parked & not charging is converted to kWh
        via ``usable_battery_kwh``. Resets at local midnight. ``parked=None``
        means "parked state unknown from this source" — keep the reference and
        only fold in a drop if we have SOC.
        """
        self.reset_parked_consumption_daily()

        if soc is not None and not 0.0 <= soc <= 100.0:
            soc = None

        now = datetime.now(timezone.utc)
        local_tz = self._local_timezone()
        local_today = now.astimezone(local_tz).date()
        cross_midnight = (
            self._parked_ref_time is not None
            and self._parked_ref_time.astimezone(local_tz).date() < local_today
        )

        if parked is False or charging:
            # Leaving the parked-idle window (car about to drive, or plugged
            # in). Capture any drain accrued since the last parked sample
            # before dropping the reference — the only chance to count an
            # overnight sleep drain if no idle sample arrived in between, but
            # only if it looks like genuine standby drain (see rate check).
            if (
                not charging
                and self._parked_ref_soc is not None
                and soc is not None
                and not cross_midnight
            ):
                drain = self._parked_ref_soc - soc
                if 0.0 < drain and self._plausible_parked_drain(drain, now):
                    self.parked_soc_drop_pct += drain
                    self.parked_consumption_kwh += (
                        drain / 100.0
                    ) * self.usable_battery_kwh
            self._parked_ref_soc = None
            self._parked_ref_time = None
            return

        if soc is None:
            return

        if self._parked_ref_soc is None:
            self._parked_ref_soc = soc
            self._parked_ref_time = now
            return

        delta = self._parked_ref_soc - soc
        if delta > 0 and cross_midnight:
            # Issue #86: the drop spans midnight, so which day(s) it belongs
            # to is not known. Do not attribute it to today; re-baseline and
            # let later same-day drops count.
            _LOGGER.info(
                "Parked drain (%s): ignoring %.0f%% step across midnight "
                "(no evidence for a precise day)",
                source, delta,
            )
            self._parked_ref_soc = soc
            self._parked_ref_time = now
            return
        if delta <= 0:
            # SOC steady, or rose (measurement noise / BMS recalibration while
            # sitting) — never negative energy; just move the reference.
            if delta < 0:
                self._parked_ref_soc = soc
                self._parked_ref_time = now
            return

        if not self._plausible_parked_drain(delta, now):
            # Too fast for standby drain — a drive almost certainly happened
            # between samples (common when the MQTT fanout was stuck so we
            # never saw the car move). Re-baseline without counting it.
            _LOGGER.info(
                "Parked drain (%s): ignoring %.0f%% step over %.1fh — not "
                "plausible standby drain (likely a drive)",
                source,
                delta,
                (now - self._parked_ref_time).total_seconds() / 3600
                if self._parked_ref_time
                else -1,
            )
            self._parked_ref_soc = soc
            self._parked_ref_time = now
            return

        self.parked_soc_drop_pct += delta
        self.parked_consumption_kwh += (delta / 100.0) * self.usable_battery_kwh
        self._parked_ref_soc = soc
        self._parked_ref_time = now
        _LOGGER.debug(
            "Parked drain (%s): -%.1f%% -> +%.3f kWh (day total %.3f kWh)",
            source,
            delta,
            (delta / 100.0) * self.usable_battery_kwh,
            self.parked_consumption_kwh,
        )

    def _plausible_parked_drain(self, drain_pct: float, now: datetime) -> bool:
        """True if a SOC drop is slow enough to be genuine standby drain.

        A parked G6 loses at most ~2%/h even with X-Guard recording; anything
        materially faster means driving energy is mixed in. Without a known
        elapsed time (shouldn't happen once a reference is set) fall back to a
        small absolute cap.
        """
        if drain_pct > _MAX_PARKED_DRAIN_STEP_PCT:
            return False
        ref_time = self._parked_ref_time
        if ref_time is None:
            return drain_pct <= 2.0
        elapsed_h = (now - ref_time).total_seconds() / 3600
        if elapsed_h <= 0:
            return drain_pct <= 2.0
        return (drain_pct / elapsed_h) <= _MAX_PARKED_DRAIN_RATE_PCT_PER_H

    def _drive_coord(self, key: str) -> float | None:
        """Read latitude/longitude from the last MQTT drive payload."""
        try:
            val = self.data["msg_content"]["interval"]["drive"][key]
        except (KeyError, TypeError):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    @property
    def latitude(self) -> float | None:
        """Vehicle latitude from the last MQTT state, if known."""
        return self._drive_coord("latitude")

    @property
    def longitude(self) -> float | None:
        """Vehicle longitude from the last MQTT state, if known."""
        return self._drive_coord("longitude")

    def set_rest_data(self, data: dict[str, Any]) -> None:
        """Store REST API polled data and notify entities."""
        self._rest_data.update(data)
        if "xos_version" in data:
            new_xos = data["xos_version"]
            old_xos = self.xos_version
            self.xos_version = new_xos
            if old_xos and new_xos and old_xos != new_xos:
                _LOGGER.warning(
                    "XOS version changed: %s -> %s (firing xpeng_xos_version_changed)",
                    old_xos, new_xos,
                )
                self.hass.bus.async_fire(
                    "xpeng_xos_version_changed",
                    {"vin": self.vin, "old_version": old_xos, "new_version": new_xos},
                )
        if "vehicle_image_url" in data:
            self.vehicle_image_url = data["vehicle_image_url"]
        if "vehicle_appearance" in data:
            self.vehicle_appearance = data["vehicle_appearance"]
        if "vehicle_type_code" in data:
            self.vehicle_type_code = data["vehicle_type_code"]
        # Manufacturer identity (v2/myVehicles). series_name is the only
        # reliable source of the trade name / series — never infer it from VIN.
        for _key in (
            "series_name",
            "series_code",
            "vehicle_type_name",
            "nick_name",
            "diagram_version",
        ):
            if _key in data:
                setattr(self, _key, data[_key])
        if "maintenance" in data:
            self.maintenance_data = data["maintenance"]
        if "xcombos" in data:
            self.xcombos = data["xcombos"]
        if "energy_report" in data:
            self.energy_report = data["energy_report"]
        if "weather" in data:
            self.weather = data["weather"]
        if "remote_capabilities" in data:
            self.remote_capabilities = data["remote_capabilities"]
        for key in ("vehicle_hardware", "vehicle_local_config"):
            values = data.get(key)
            if isinstance(values, dict) and values:
                # Partial REST results must not erase previously known flags.
                setattr(self, key, {**getattr(self, key, {}), **values})
        if "vehicle_extension" in data:
            self.vehicle_extension = data["vehicle_extension"]
        if "widget_state" in data:
            # Feed the parked-drain estimate first — it must see the widget SOC
            # even when the merge below decides MQTT data is "fresh" (stub
            # frames defeat that gate for hours at a time).
            self.observe_widget_soc(data["widget_state"])
            self._merge_widget_state_if_mqtt_stale(data["widget_state"])
        if "ota_upgrade_info" in data:
            self.ota_upgrade_info = data["ota_upgrade_info"]
            self._check_ota_campaign_transition(data["ota_upgrade_info"])
        if "ota_auto_upgrade_status" in data:
            self.ota_auto_upgrade_status = data["ota_auto_upgrade_status"]
        if "ota_version_info" in data:
            self.ota_version_info = data["ota_version_info"]
        if "beta_popup" in data:
            self.beta_popup = data["beta_popup"]
        if "left_comfort_preon_seconds" in data:
            self.left_comfort_preon_seconds = data["left_comfort_preon_seconds"]
        if "hvac_schedules" in data:
            self.hvac_schedules = data["hvac_schedules"]
        if "hvac_next_start_time" in data:
            self.hvac_next_start_time = data["hvac_next_start_time"]
        if "cdu_id" in data:
            self.cdu_id = data["cdu_id"]
        if "cdu_a_or_b_flag" in data:
            self.cdu_a_or_b_flag = data["cdu_a_or_b_flag"]
        if "cdu_parts_no_eight2ten" in data:
            self.cdu_parts_no_eight2ten = data["cdu_parts_no_eight2ten"]
        if "rest_notifications" in data:
            self._process_rest_notifications(data["rest_notifications"])
        _LOGGER.debug(
            "REST data updated: xos=%s, image=%s, vtc=%s",
            self.xos_version,
            bool(self.vehicle_image_url),
            self.vehicle_type_code,
        )
        # Re-notify entities so REST-sourced sensors update
        if self._last_full_data:
            self.async_set_updated_data(self._last_full_data)

    def mqtt_energy_stale(self, seconds: float = WIDGET_MERGE_STALE_SECONDS) -> bool:
        """Whether the push stream has been silent long enough for the fallback.

        Gated on last_energy_data_timestamp, NOT last_data_timestamp: a partial
        ping that only refreshes e.g. door/window/ext still bumps the latter
        (correctly, for the silence watchdog) but must not be mistaken for a
        fresh battery/range reading — that masking bug is what let
        battery_soc/range sit hours stale in practice even though the connection
        looked "not stale" the whole time (2026-09-15).

        This is the single answer to "is the widget better than what we hold?".
        The merge uses it to protect a fresh push, and the fast widget poll uses
        it to decide whether asking the widget is worth an API call.

        "Fresh" means the energy values *moved*, not merely that a frame carried
        the fields: a wedged fan-out replays the same snapshot, and counting a
        replay as freshness kept this gate shut for as long as the wedge lasted
        while the app was already current (issue #34). See
        ``energy_guard.energy_moved``.
        """
        if self._last_full_data is None or self.last_energy_data_timestamp is None:
            return True
        return (
            datetime.now(timezone.utc) - self.last_energy_data_timestamp
        ).total_seconds() > seconds

    def energy_data_age_seconds(self) -> float | None:
        """Seconds since the energy values were last *measured* differently.

        Issue #34's reporter asked for exactly this: the boundary between "MQTT
        delivered a state" and "that state carried a new SOC". The two are
        deliberately different clocks here - ``last_energy_data_timestamp`` only
        moves when the charge or odometer values change (a replay of the same
        snapshot is not freshness, see ``energy_guard.energy_moved``) - so this
        age is the honest answer to "when was the battery last actually
        measured?". None means nothing has carried a changed energy value since
        the integration started, including after a restart.
        """
        if self.last_energy_data_timestamp is None:
            return None
        return max(
            0.0,
            (
                datetime.now(timezone.utc) - self.last_energy_data_timestamp
            ).total_seconds(),
        )

    def door_state_age_seconds(self) -> float | None:
        """Seconds since the ``door`` section was last really refreshed.

        The door block is the one a parked car stops sending first: it goes
        quiet *before* the walk-away lock, so the lock and trunk can read
        values hours old while every energy field in the same state is fresh
        (issue #32). None means nothing has carried that section yet this
        session - a restored snapshot is not evidence of when the car last
        reported its doors, so it is reported as unknown rather than as fresh.
        """
        if self.door_data_timestamp is None:
            return None
        return max(
            0.0,
            (datetime.now(timezone.utc) - self.door_data_timestamp).total_seconds(),
        )

    def _door_section_stale(
        self, seconds: float = WIDGET_MERGE_STALE_SECONDS
    ) -> bool:
        """Whether the door section is old enough for the fallback to correct.

        The mirror of ``mqtt_energy_stale`` for this element. Unknown counts as
        stale: there is no held door state worth protecting, and the widget's
        own values are still value-checked before they are believed.
        """
        age = self.door_state_age_seconds()
        return age is None or age > seconds

    def _merge_widget_state_if_mqtt_stale(self, widget: Any) -> None:
        """REST fallback: push widget_state through as if it were an MQTT update.

        XPENG's MQTT push-fanout intermittently goes silent (server-side stuck
        session-routing — see [[project-xpeng-stuck-session-routing]]) while the
        REST tier stays healthy. The widget endpoint returns data in the same
        shape as MQTT `instant.*` so we can merge it into _last_full_data and
        existing sensors will pick it up automatically via their value_paths.
        Only merge when the last MQTT message carrying real charge/odometer
        data is older than 5 min — otherwise MQTT is the source of truth and
        we don't want to overwrite fresher data with the widget's smaller
        field set. Gated on last_energy_data_timestamp, NOT last_data_timestamp:
        a partial ping that only refreshes e.g. door/window/ext still bumps
        last_data_timestamp (correctly, for the silence watchdog) but must not
        be mistaken for a fresh battery/range reading — that masking bug is
        what let battery_soc/range sit hours stale in practice even though
        the connection looked "not stale" the whole time (2026-09-15). Do NOT
        update either timestamp here; the silence watchdog relies on
        last_data_timestamp tracking true MQTT traffic freshness so it can
        still trigger forced reconnects.
        """
        _LOGGER.info(
            "Merge entry: widget_type=%s top_keys=%s last_energy_data_ts=%s",
            type(widget).__name__,
            list(widget.keys())[:8] if isinstance(widget, dict) else None,
            self.last_energy_data_timestamp.isoformat()
            if self.last_energy_data_timestamp else None,
        )
        if not isinstance(widget, dict):
            return
        now = datetime.now(timezone.utc)
        mqtt_stale = self.mqtt_energy_stale()
        _LOGGER.info(
            "Merge stale check: mqtt_stale=%s _last_full_data=%s",
            mqtt_stale, "set" if self._last_full_data else "None",
        )
        if not mqtt_stale:
            return
        # The fallback is only better than what we hold while it is *newer*.
        # A widget replaying an older snapshot (same wedged upstream) must not
        # overwrite the fresher MQTT state either - same odometer rule, applied
        # in the other direction.
        widget_odometer = odometer_from_widget(widget)
        # A sentinel is not an older snapshot, it is no snapshot at all. Asked
        # first because it would otherwise always match the replay rule below
        # (-1 is behind any odometer a car has) and be reported as the wrong
        # fault: #21 chased a replay for eight hours while the second entry's
        # account simply had nothing to give. Keep it out of the merge too - a
        # merged -1 would put -1 km on the odometer sensor.
        if is_sentinel_odometer(widget_odometer):
            _LOGGER.warning(
                "Not merging the REST widget: it carries no usable odometer "
                "(%s km, XPENG's \"no data\" placeholder) — this entry has no "
                "authorised vehicle data right now, so there is nothing to "
                "merge. This is not a replay of an older snapshot; if it "
                "persists, check this entry's tokens and whether its MQTT "
                "connection is being refused (rc=Not authorized).",
                widget_odometer,
            )
            return
        if is_replay(widget_odometer, self.max_odometer):
            # Issue #34 (2026-11-27): the reporter's widget repeatedly returned
            # 14 488 km against 15 158 km held, 218 times, with the car charging
            # and the cloud app current. The fallback cannot repair that - the
            # cloud snapshot is the older one - so record it as evidence for the
            # watchdog's bounded cloud-stall escalation instead of only warning.
            self.last_widget_behind_at = time.time()
            _LOGGER.warning(
                "Not merging the REST widget: its odometer %s km is behind the "
                "%s km already held — it is replaying an older snapshot",
                widget_odometer, self.max_odometer,
            )
            return
        # The fallback is also the only evidence of movement while the push
        # stream is wedged, and a force-upload cannot wake a moving car: an
        # odometer ahead of the held state, or a drive state that is not P,
        # lets the watchdog recover outside the 12 h sleeping-car budget. Issue
        # #3 (2026-10-23): 426 minutes stale with a stuck "parked" verdict
        # while the REST odometer advanced 67 km. See
        # drive_evidence.rest_motion_evidence.
        moving, motion_reason = rest_motion_evidence(widget, self._last_full_data)
        if moving:
            self.last_motion_at = time.time()
            try:
                self.activity.observe_widget(
                    self.last_motion_at, moving=True, motion_reason=motion_reason
                )
                self.update_activity()
            except Exception:  # noqa: BLE001 - a diagnostic must not break the merge
                _LOGGER.debug("Activity widget observation failed", exc_info=True)
            _LOGGER.info(
                "REST fallback shows the car moving while the push stream is "
                "silent (%s) — arming the bounded motion escalation",
                motion_reason,
            )
            # Let the watchdog act now rather than at its next tick.
            callback = getattr(self, "on_motion_evidence", None)
            if callback is not None:
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Motion-evidence callback failed", exc_info=True)
        # widget has top-level keys like charge/hvac/door/window/odometer/ext/fuelTank
        widget_sections: dict[str, Any] = {}
        door_overlay: dict[str, int] = {}
        door_refused: list[str] = []
        for key, val in widget.items():
            if not isinstance(val, dict) or key == "timer":
                continue
            if key not in _REST_MERGE_EXCLUDED_SECTIONS:
                # The widget reports a field it has no value for as null - a
                # parked G6 answers {"charge": {"battery_keep_warm_status":
                # null}, "hvac": {...}, "protectMode": {...}} (measured
                # 2026-12-10). Merged as-is, the null overwrites the reading
                # the push stream left there, so the climate entity, Pet mode
                # and Battery preheating fell back to "unknown" minutes after
                # every wake. A null is "not reported", never a value: drop it
                # and keep what is held.
                reported = {k: v for k, v in val.items() if v is not None}
                if reported:
                    widget_sections[key] = reported
                continue
            if key != "door":
                continue
            # Issue #32: the lock and trunk are the fields a parked car stops
            # pushing. Take them from the widget only while the held door
            # section is stale too, so a fresh push is never overwritten, and
            # only the values door_guard can interpret.
            _LOGGER.debug("REST fallback: widget door block %s", val)
            if self._door_section_stale(WIDGET_MERGE_STALE_SECONDS):
                door_overlay, door_refused = widget_door_overlay(val)
                if door_overlay:
                    widget_sections[key] = door_overlay
        if door_overlay:
            _LOGGER.info(
                "REST fallback: door section was %.0f min old — taking %s from "
                "the widget (refused: %s)",
                (self.door_state_age_seconds() or 0.0) / 60,
                door_overlay,
                sorted(door_refused) or "none",
            )
        elif door_refused:
            _LOGGER.debug(
                "REST fallback: refused the widget's door values %s — the held "
                "section stands; this car may report them on another scale",
                door_refused,
            )
        skipped = sorted(
            k for k, v in widget.items()
            if isinstance(v, dict)
            and k in _REST_MERGE_EXCLUDED_SECTIONS
            and k != "door"
        )
        if skipped:
            _LOGGER.debug(
                "REST fallback: not merging body-panel sections %s "
                "(MQTT is authoritative for these)", skipped,
            )
        if not widget_sections:
            return
        base = dict(self._last_full_data) if self._last_full_data else {}
        msg_content = dict(base.get("msg_content", {}))
        instant = dict(msg_content.get("instant", {}))
        # Merge: widget fields overlay existing instant — existing fields kept
        # if widget doesn't supply them (widget has fewer fields than MQTT)
        for key, val in widget_sections.items():
            existing = instant.get(key)
            if isinstance(existing, dict):
                merged_section = {**existing, **val}
                if key == "odometer":
                    held_range_type = existing.get("range_type")
                    widget_range_type = val.get("range_type")
                    if (
                        held_range_type is not None
                        and widget_range_type is not None
                        and widget_range_type != held_range_type
                    ):
                        # Issue #28: The REST widget fallback reports range in
                        # a cloud-fixed standard (typically NEDC, range_type=1),
                        # while the car's push stream reports the driver's
                        # in-car preference (Dynamic=4, WLTP=2, CLTC=3).
                        # Overwriting with the widget's mismatched standard
                        # makes the range and range_type sensors alternate
                        # between the two standards while parked. Preserve the
                        # car's configured standard and range reading when the
                        # widget reports a different standard.
                        _LOGGER.debug(
                            "REST fallback: keeping car's range standard %s "
                            "(%s km) over widget standard %s (%s km)",
                            held_range_type,
                            existing.get("avalible_driving_distance"),
                            widget_range_type,
                            val.get("avalible_driving_distance"),
                        )
                        merged_section["range_type"] = held_range_type
                        if "avalible_driving_distance" in existing:
                            merged_section["avalible_driving_distance"] = existing[
                                "avalible_driving_distance"
                            ]
                instant[key] = merged_section
            else:
                instant[key] = val
        # The widget is a second source of the same placeholder readings (#25's
        # 87.5 °C cabin, the tyres' 0 or ~700 kPa): repair it before the merge is
        # adopted, against the state the merge is replacing.
        instant = with_previous_unreported(instant, self._last_full_data)
        msg_content["instant"] = instant
        merged = {**base, "msg_content": msg_content, "vin": self.vin}
        # The other ingest path can carry the same "no data" -1 (issue #24): the
        # widget overlays its charge section onto the held state, so a sentinel
        # there would overwrite a real reading and then be persisted. Repaired
        # against the state it is replacing, which is the value worth keeping.
        merged = with_previous_charge(merged, self._last_full_data)
        msg_content = merged.get("msg_content", msg_content)
        self._last_full_data = merged
        # The widget is a cloud reading taken moments ago, so the door section
        # is as fresh as this poll - that is what keeps a second overlay from
        # running against data it just wrote (and what the entities' age
        # attribute reports).
        # The widget is usable again; the cloud-stall evidence is spent.
        self.last_widget_behind_at = 0.0
        self.last_rest_merge_at = time.time()
        if door_overlay:
            self.door_data_timestamp = now
        # Teach the MQTT client's partial-merge baseline what the merge just
        # decided. Otherwise the next charge-less partial (a door ping, or the
        # car's own short ack) merges onto the pre-merge snapshot and pushes
        # that back through set_vehicle_data - the measured 49 -> 50 -> 49
        # flip. The adopted dict must not be mutated afterwards; it is the same
        # msg_content stored in _last_full_data above.
        if self._baseline_sink is not None:
            self._baseline_sink(msg_content)
        # The widget is now the freshest source we hold, so its odometer becomes
        # the replay floor for the pushes that follow (that is what stops the
        # stale push from overwriting this merge 1 minute later).
        if widget_odometer is not None:
            self.max_odometer = max(self.max_odometer or widget_odometer, widget_odometer)
        silence = (
            (now - self.last_data_timestamp).total_seconds()
            if self.last_data_timestamp else -1
        )
        _LOGGER.info(
            "Merged widget_state (REST fallback) into vehicle data — MQTT silent for %.0fs",
            silence,
        )
        # Persist so a subsequent restart keeps these values too.
        self._persist_state()
        # The caller (set_rest_data) does async_set_updated_data after this
        # returns, so we don't double-notify.

    def _check_ota_campaign_transition(self, info: Any) -> None:
        """Detect when XPENG enrols the VIN in an OTA campaign.

        getUpgradeInfo returns an error envelope (e.g. code=14000002) while no
        campaign is open. Once XPENG assigns an upgradeId, the same endpoint
        starts returning real data. Fire xpeng_ota_available once on that
        transition so users can be notified instantly instead of waiting for
        the auto-upgrade rollout wave.
        """
        if not isinstance(info, dict):
            return
        # The body may be either the raw response or already-unwrapped data.
        # Real upgrade info has upgradeId, osVersion, releaseNotesUrl, etc.
        # Error envelopes have only code/msg.
        payload = info.get("data") if isinstance(info.get("data"), dict) else info
        upgrade_id = payload.get("upgradeId") if isinstance(payload, dict) else None
        if not isinstance(upgrade_id, int) or upgrade_id <= 0:
            return
        if upgrade_id == self._last_seen_upgrade_id:
            return
        prev = self._last_seen_upgrade_id
        self._last_seen_upgrade_id = upgrade_id
        event_payload = {
            "vin": self.vin,
            "upgradeId": upgrade_id,
            "previousUpgradeId": prev,
            "osVersion": payload.get("osVersion"),
            "osName": payload.get("osName"),
            "releaseNotesUrl": payload.get("releaseNotesUrl"),
            "estimateCostMinutes": payload.get("estimateCostMinutes"),
            "packageSize": payload.get("packageSize"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        _LOGGER.warning(
            "OTA campaign opened for VIN %s: upgradeId=%s target=%s — firing xpeng_ota_available",
            self.vin, upgrade_id, payload.get("osVersion"),
        )
        self.hass.bus.async_fire("xpeng_ota_available", event_payload)

    def _now_str(self) -> str:
        """Return current local time as HH:MM:SS string."""
        return datetime.now().strftime("%H:%M:%S")

    def set_listener_message(self, topic: str, payload: str) -> None:
        """Store an MQTT listener message, append to log, fire event.

        Rate-limited on purpose, because the listener can be pointed at a firehose.
        ``mqtt_listener_topics: "#"`` subscribes to the whole broker, and the discovery
        candidates include ``Xmart/Car/+/State/CanPack1s`` - the car's 1 Hz CAN broadcast.
        Doing the expensive work per message - an HA event plus a full coordinator update,
        which re-renders every entity and writes recorder rows - is enough to wedge Home
        Assistant, which is what happened to a user on 0.4.30 with exactly those two
        settings enabled. Counters and the last message stay exact; only the event and the
        entity refresh are coalesced.
        """
        self.listener_last_topic = topic
        self.listener_last_payload = payload[:4000]  # Truncate large payloads
        self.listener_last_timestamp = datetime.now(timezone.utc)
        self.listener_message_count += 1

        # Append to rolling log buffer
        preview = payload[:200].replace("\n", " ")
        self.listener_log.append(
            f"{self._now_str()} MSG {topic} ({len(payload)}B) {preview}"
        )

        # Coalesce the expensive half. `callback` is scheduled from the paho thread, so a
        # burst arrives as a burst here; one event and one entity refresh per interval is
        # what the diagnostic sensors need, and the count above still tells the whole story.
        now = time.monotonic()
        if now - self._last_listener_update < LISTENER_UPDATE_INTERVAL:
            return
        self._last_listener_update = now

        # Fire HA event for real-time streaming
        self.hass.bus.async_fire(
            "xpeng_mqtt_message",
            {
                "topic": topic,
                "size": len(payload),
                "preview": payload[:500],
                "timestamp": self.listener_last_timestamp.isoformat(),
            },
        )

        _LOGGER.debug(
            "Listener message #%d on %s (%d bytes)",
            self.listener_message_count, topic, len(payload),
        )
        # Notify entities so diagnostic sensors update
        if self._last_full_data:
            self.async_set_updated_data(self._last_full_data)

    def record_subscription_result(
        self, topic: str, accepted: bool, reason: str = ""
    ) -> None:
        """Record whether a topic subscription was accepted or rejected."""
        now = datetime.now(timezone.utc)
        self.listener_discovery_results[topic] = {
            "accepted": accepted,
            "reason": reason,
            "timestamp": now.isoformat(),
        }
        if accepted:
            if topic not in self.listener_accepted_topics:
                self.listener_accepted_topics.append(topic)
            _LOGGER.info("Topic discovery: ACCEPTED %s (%s)", topic, reason)
        else:
            if topic not in self.listener_rejected_topics:
                self.listener_rejected_topics.append(topic)
            _LOGGER.debug("Topic discovery: REJECTED %s (%s)", topic, reason)

        # Append to rolling log buffer
        status = "ACCEPTED" if accepted else "REJECTED"
        reason_str = f" ({reason})" if reason else ""
        self.listener_log.append(
            f"{self._now_str()} SUB {topic} -> {status}{reason_str}"
        )

        # Fire HA event for real-time streaming
        self.hass.bus.async_fire(
            "xpeng_mqtt_discovery",
            {
                "topic": topic,
                "accepted": accepted,
                "reason": reason,
                "timestamp": now.isoformat(),
            },
        )

        # Notify entities so diagnostic sensors update
        if self._last_full_data:
            self.async_set_updated_data(self._last_full_data)

    def _process_rest_notifications(self, payload: Any) -> None:
        """Diff REST notification list against seen IDs and fire events for new ones."""
        items = payload
        if isinstance(payload, dict):
            for key in ("list", "records", "data", "items", "messages"):
                inner = payload.get(key)
                if isinstance(inner, list):
                    items = inner
                    break
        if not isinstance(items, list):
            _LOGGER.debug("REST notifications payload not a list: %s", type(payload).__name__)
            return

        # On the first poll, prime the seen set without firing events.
        # Otherwise every existing notification would fire on integration start.
        if not self._rest_notifications_primed:
            for item in items:
                if isinstance(item, dict):
                    nid = self._notification_id(item)
                    if nid:
                        self._seen_rest_notification_ids.add(nid)
            self._rest_notifications_primed = True
            _LOGGER.info(
                "Primed REST notification baseline: %d existing entries",
                len(self._seen_rest_notification_ids),
            )
            return

        new_count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            nid = self._notification_id(item)
            if not nid or nid in self._seen_rest_notification_ids:
                continue
            self._seen_rest_notification_ids.add(nid)
            notification = dict(item)
            notification["source"] = "rest"
            notification["msg_id"] = nid
            self.record_notification(notification)
            new_count += 1
        if new_count:
            _LOGGER.info("REST poll: %d new notification(s) fired", new_count)

    @staticmethod
    def _notification_id(item: dict[str, Any]) -> str:
        """Extract a stable identifier from a notification item.

        Namespaced by category. Ids come from one sequence per category, so the
        same numeric id can legitimately appear under Vehicle *and* Charging -
        without the prefix the second one would be treated as already-seen and
        silently dropped.
        """
        for key in ("msgId", "messageId", "id", "msg_id", "notificationId"):
            v = item.get(key)
            if v not in (None, ""):
                category = item.get("classification") or item.get("category") or ""
                return f"{category}:{v}" if category else str(v)
        return ""

    def record_notification(self, notification: dict[str, Any]) -> None:
        """Record a notification (REST-polled or msg_type=3 push) and fire HA event."""
        now = datetime.now(timezone.utc)
        self.notification_count += 1
        # REST items already arrive carrying `raw` from parse_notification_item;
        # a msg_type=3 push is its own raw record. Captured before the
        # timestamp/local_time fields below, which we add rather than receive.
        notification.setdefault("raw", dict(notification))
        # A polled item already carries XPENG's claimed time in `timestamp`
        # (parsed from createTime); a push has none, so the moment we record it
        # is the best available. Overwriting the claim made `delay_s` measure
        # "age since this poll" - growing on every read - and hid the claimed
        # time from automations, which is what the docs had always promised.
        notification.setdefault("timestamp", now.isoformat())
        notification["local_time"] = self._now_str()
        # Stamped once, at record time: collected_at speaks for itself, and
        # delay_s = collected_at - claimed is the real latency. Recomputing it
        # when the entity is read would turn it into time-since-collection.
        notification["collected_at"] = now.isoformat()
        notification.setdefault(
            "delay_s",
            poll_status.notification_delay_seconds(
                str(notification.get("timestamp") or ""), now.timestamp()
            ),
        )
        self.notifications.append(notification)

        # Append to listener log buffer too
        stype = notification.get("service_type", "?")
        code = notification.get("code", "?")
        msg = notification.get("message", "")
        self.listener_log.append(
            f"{self._now_str()} NOTIFY svc={stype} code={code} {msg}"
        )

        # Fire HA event for automations
        self.hass.bus.async_fire("xpeng_notification", notification)

        _LOGGER.info(
            "Push notification #%d: service_type=%s code=%s msg=%s",
            self.notification_count, stype, code, msg,
        )

        # Notify entities so sensors update.
        #
        # Unconditional: a notification is a first-class update, and gating this
        # on `_last_full_data` meant a notification could never surface until
        # some unrelated vehicle state had been cached first. Observed on a
        # fresh install - the notification was recorded and the event fired, but
        # the Last-notification sensor stayed at `unknown` because no full poll
        # had landed yet.
        self.async_set_updated_data(self._last_full_data or {})

    def record_command_feedback(self, feedback: dict[str, Any]) -> None:
        """Record a command response and fire xpeng_command_feedback HA event."""
        now = datetime.now(timezone.utc)
        self.command_feedback_count += 1
        feedback = dict(feedback)
        feedback["timestamp"] = now.isoformat()
        feedback["local_time"] = self._now_str()
        self.command_feedbacks.append(feedback)
        self.last_command_feedback = feedback

        stype = feedback.get("service_type", "?")
        code = feedback.get("code", "?")
        msg = feedback.get("message", "")
        self.listener_log.append(
            f"{self._now_str()} CMD svc={stype} code={code} {msg}"
        )

        self.hass.bus.async_fire(
            "xpeng_command_feedback",
            {
                "service_type": stype,
                "msg_type": feedback.get("msg_type"),
                "code": code,
                "message": msg,
                "msg_id": feedback.get("msg_id"),
            },
        )

        _LOGGER.info(
            "Command feedback #%d: service_type=%s code=%s msg=%s",
            self.command_feedback_count, stype, code, msg,
        )

        self._merge_command_state(feedback)

        if self._last_full_data:
            self.async_set_updated_data(self._last_full_data)

    def _merge_command_state(self, feedback: dict[str, Any]) -> bool:
        """Fold a command's own acknowledgement into the cached state.

        The response to a command is a status report, not an echo of the request: its
        ``msg_content`` keys are the ones an ``instant`` section already holds, which is
        what makes the acknowledgement usable as the confirmation.

        The charge, seat and window subsystems report measured fields:

        * ``service_type 4`` (charge) answers ``set_charge_limit`` with
          ``{"charge_status": 15, "slow_charge_port_status": 2, "fast_charge_port_status": 2,
          "max_range_charge": 90}`` — the ``instant.charge`` fields, measured 2026-10-13.
          Without this the Charge limit entity showed whatever the last full snapshot said
          until the car next woke, so a command that *had* been applied read as "the value
          never changed". Merging costs no wake.
        * ``service_type 30`` (seats) carries a flat seat snapshot - ``left_rear_seat_heat``,
          ``passenger_seat_ventilation`` and the rest of ``instant.seat`` - measured
          2026-10-14. This is the *only* place seat changes are reported, so before it was
          merged a seat switched on from XPENG's app kept reading ``Off`` here, and picking
          ``Off`` again is not a change, so it could not be switched off either.

        Timestamps are deliberately untouched: ``last_data_timestamp`` tracks true MQTT
        state traffic and the silence watchdog relies on it.
        """
        section = COMMAND_STATE_SECTIONS.get(feedback.get("service_type"))
        if section is None:
            return False
        if feedback.get("code") not in (200, "200"):
            return False
        content = feedback.get("content")
        if not isinstance(content, dict):
            return False
        fields = {k: v for k, v in content.items()
                  if k not in ("code", "msg", "cmd_type", "cmd_value")}
        if not fields:
            return False
        # Nothing cached yet: building a state out of a command's answer alone
        # would publish a partial snapshot that every other sensor then reads
        # as its new value.
        if not self._last_full_data:
            return False

        base = dict(self._last_full_data)
        msg_content = dict(base.get("msg_content", {}))
        instant = dict(msg_content.get("instant", {}))
        instant[section] = {**instant.get(section, {}), **fields}
        msg_content["instant"] = instant
        self._last_full_data = {**base, "msg_content": msg_content, "vin": self.vin}
        if section == "door":
            # A lock/trunk acknowledgement is a measured door snapshot: the only
            # door data that arrives on purpose while the car is awake, so it
            # resets the age the entities report.
            self.door_data_timestamp = datetime.now(timezone.utc)
        if self._baseline_sink is not None:
            self._baseline_sink(msg_content)
        _LOGGER.debug(
            "Merged service_type %s response into cached state: instant.%s <- %s",
            feedback.get("service_type"), section, sorted(fields),
        )
        return True

    @property
    def vehicle_parked(self) -> bool | None:
        """Return whether the vehicle is parked.

        The rules live in drive_evidence.view(), which also returns the reason
        behind the verdict: speed > 0 means definitely not parked, otherwise a
        shift_state of P means parked and anything else that cannot be read
        means "no evidence" (None). Callers treat None as *not moving* - see
        poll_status.is_active - so this is deliberately conservative.
        """
        return drive_view(self._last_full_data)["parked"]

    def motion_evidence_recent(self, seconds: float = MOTION_EVIDENCE_SECONDS) -> bool:
        """Whether anything showed the car moving within the last *seconds*.

        The cadence reads this so a drive that the payloads did not describe
        still counts as driving (issue #35). Deliberately a *recent* window and
        not a latch: a car parked after the drive must fall back to the
        sleeping-car cadence, or every parked evening would be force-uploaded.
        """
        return self._activity_tracker().motion_recent(time.time(), seconds)

    def _activity_tracker(self) -> ActivityTracker:
        """The activity tracker, which holds the views' motion evidence.

        Created here if missing: test doubles build the coordinator with
        object.__new__ and never run __init__.
        """
        tracker = self.__dict__.get("activity")
        if tracker is None:
            tracker = self.__dict__["activity"] = ActivityTracker()
        return tracker

    @property
    def last_motion_at(self) -> float:
        """When something last showed the car moving; 0.0 once a P cleared it.

        A speed or a gear other than P in an accepted state, an odometer
        advance, or the REST fallback seeing it move while the push stream was
        silent (odometer ahead, or a drive state that is not P - see
        drive_evidence.rest_motion_evidence). A frame with its own drive block
        showing P resets it. The watchdog reads this to justify an escalation a
        force-upload cannot turn into a wake - see
        watchdog_policy.should_escalate_moving. Held by the activity tracker
        (``view_motion_at``); the rules are ``ActivityTracker.note_*``.
        """
        return self._activity_tracker().view_motion_at

    @last_motion_at.setter
    def last_motion_at(self, value: float) -> None:
        self._activity_tracker().view_motion_at = value

    @property
    def last_odometer_advance_at(self) -> float:
        """When an accepted frame carried an odometer ahead of the one held.

        Issue #35. Separate from ``last_motion_at`` because it survives a frame
        that *says* P: a stale ``instant.drive`` block must not be able to
        reset the only evidence that the car is actually moving. Held by the
        activity tracker (``view_odometer_at``).
        """
        return self._activity_tracker().view_odometer_at

    @last_odometer_advance_at.setter
    def last_odometer_advance_at(self, value: float) -> None:
        self._activity_tracker().view_odometer_at = value

    @property
    def parking_view(self) -> dict[str, Any]:
        """The parked verdict with the fields and reason behind it.

        For diagnostics only: a user on issue #3 asked which field decided the
        verdict, and the capture they had could not say.
        """
        return drive_view(self._last_full_data)

    def note_drive_evidence(
        self, data: dict[str, Any], allow_clear: bool = True
    ) -> None:
        """Record whether the frame just accepted showed the car moving.

        A car that was moving when the data stopped cannot be woken by a
        force-upload, so this is what lets the watchdog spend one outside the
        12 h sleeping-car budget (watchdog_policy.should_escalate_moving). A
        later frame showing P clears it, so a car that has since parked cannot
        inherit the earlier drive's allowance. A frame with no drive block
        leaves it alone: no evidence is not evidence of parking.
        """
        view = drive_view(data)
        # Only a frame that carried its own drive block may say "parked"; a
        # merged-in old P must not wipe REST motion evidence.
        self._activity_tracker().note_drive(
            time.time(),
            moving=view["moving"],
            parked=view["parked"],
            allow_clear=allow_clear,
        )

    @property
    def external_charging_hint(self) -> bool:
        """Has something outside the car said a charge session may be running?

        Set by the ``xpeng.charging_hint`` service, which is how a charger or its
        integration tells us "current is flowing now" without waiting for the car
        to admit it - this car can take minutes to say so, and says nothing at all
        while it sleeps.

        It raises how often we *ask* and nothing else: the periodic query stays
        passive while only the hint is set (see ``_send_periodic_query``), so a
        wrong hint costs a few cloud round trips and never wakes a sleeping car.
        """
        return time.time() < self._charging_hint_until

    def set_charging_hint(self, seconds: float) -> None:
        """Arm (or clear, with 0) the external charging hint for ``seconds``."""
        self._charging_hint_until = time.time() + max(0.0, float(seconds))

    @property
    def is_charging(self) -> bool:
        """Return whether the vehicle is currently charging.

        Same logic as the ``charging`` binary sensor: charging_state 2 is
        car-initiated charging; interval charge power > 0 catches external
        charging (e.g. EVCC) where charging_state isn't set. Used by the
        periodic-query and watchdog timers to decide their cadence — we poll
        frequently while charging and go quiet otherwise so we don't keep a
        parked car awake.
        """
        return state_is_charging(self._last_full_data)

    @property
    def last_full_data(self) -> dict[str, Any] | None:
        """Return the last full vehicle state (or None if never received)."""
        return self._last_full_data
