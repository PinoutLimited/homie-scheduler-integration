"""Scheduler coordinator for Scheduler integration.

Climate slots algorithm (summary):
- Items have service_start (e.g. climate.set_hvac_mode with hvac_mode: off/cool/heat) and optional service_end/duration.
- For each entity we get active_items = slots in their time window, then winning_item = active slot with the latest
  start time. When two slots overlap (e.g. Cool 08:20–09:22 and Off 08:25), the one that started later (Off) wins.
- should_be_on = winning_item exists and (for climate: winning_item's mode is not "off"). We apply only the winning
  slot's service_start/service_end and its end time.
- We enforce: if should_be_on → call service_start from winning slot; if not should_be_on and device is on → turn off.
- Per-entity timer fires at next transition (slot start or end); we re-enforce and reschedule the next timer.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any

from homeassistant.components.recorder import history as recorder_history
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import SERVICE_TURN_OFF, SERVICE_TURN_ON, STATE_ON
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
import homeassistant.util.dt as dt_util

STORAGE_VERSION = 1
STORAGE_KEY_LAST_RUNS_PREFIX = "homie_scheduler_last_runs"

from .const import (
    CONF_ENTITY_MAX_RUNTIME,
    BUTTON_SETTLE_SECONDS,
    RECOVERY_AFTER_SLOT_END_SECONDS,
    TURN_OFF_GIVE_UP_MISSING_ATTEMPTS,
    TURN_OFF_RETRY_MAX_SECONDS,
    TURN_OFF_RETRY_MIN_SECONDS,
    ITEM_DURATION,
    ITEM_ENTITY_ID,
    ITEM_ENABLED,
    ITEM_TIME,
    ITEM_WEEKDAYS,
    ITEM_SERVICE_START,
    ITEM_SERVICE_END,
    STORAGE_ACTIVE_BUTTONS,
)

_LOGGER = logging.getLogger(__name__)

TIME_PATTERN = re.compile(r"^([0-1][0-9]|2[0-3]):([0-5][0-9])$")

# Domains supported by the integration (on/off from entity state)
_SUPPORTED_DOMAINS: frozenset[str] = frozenset({
    "switch", "input_boolean", "light", "fan", "cover", "climate", "water_heater",
})
# Subset: "off" = off, any other state = on (e.g. climate heat/cool, water_heater eco/electric)
_SUPPORTED_DOMAINS_OFF_MEANS_OFF: frozenset[str] = frozenset({"climate", "water_heater"})


def _entity_state_is_on(entity_id: str, state_obj: Any) -> bool:
    """Return True if entity is considered 'on'."""
    if state_obj is None or not getattr(state_obj, "state", None):
        return False
    domain = entity_id.split(".")[0] if "." in entity_id else ""
    if domain not in _SUPPORTED_DOMAINS:
        return False
    state = str(state_obj.state).lower()
    if state in ("unavailable", "unknown"):
        return False
    if domain in _SUPPORTED_DOMAINS_OFF_MEANS_OFF:
        return state != "off"
    return state == STATE_ON.lower()


def _entity_is_unreachable(state_obj: Any) -> bool:
    """Return True if we cannot tell whether the entity is on (no state, unavailable, unknown)."""
    return state_obj is None or str(state_obj.state).lower() in ("unavailable", "unknown")


# Keys of a service call that select what it acts on
_TARGET_KEYS: frozenset[str] = frozenset({"entity_id", "device_id", "area_id", "floor_id", "label_id"})


def resolve_slot_service(entity_id: str, service: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Return (domain, service, data) for a slot's service_start/service_end.

    A slot may only control its own entity: the service must belong to the entity's domain
    (or be homeassistant.turn_on/turn_off), and the target is always the slot's entity.
    Cards up to 1.1.4 store switch.turn_on/turn_off for every device; Home Assistant's own
    turn_on/turn_off does what they mean.
    Raises ValueError for any other service.
    """
    entity_domain = entity_id.split(".")[0]
    name = str(service["name"])
    domain, method = name.split(".", 1) if "." in name else (entity_domain, name)
    if domain != entity_domain:
        if domain not in ("homeassistant", "switch") or method not in (SERVICE_TURN_ON, SERVICE_TURN_OFF):
            raise ValueError(f"Service {domain}.{method} cannot be used in a slot for {entity_id}")
        domain = "homeassistant"
    data = {k: v for k, v in (service.get("value") or {}).items() if k not in _TARGET_KEYS}
    data["entity_id"] = entity_id
    return domain, method, data


def _service_turns_off(service: dict[str, Any]) -> bool:
    """Return True if the device is expected to report off after this service."""
    if str(service["name"]).rsplit(".", 1)[-1] == SERVICE_TURN_OFF:
        return True
    return str((service.get("value") or {}).get("hvac_mode", "")).strip().lower() == "off"


def _item_duration_minutes(item: dict[str, Any]) -> int | None:
    """Return slot duration in minutes, or None if not set (slot runs indefinitely unless max_run_time caps it)."""
    d = item.get(ITEM_DURATION)
    if d is None:
        return None
    try:
        return int(d) if int(d) > 0 else 1
    except (TypeError, ValueError):
        return 1


def _climate_slot_mode_differs_from_current(
    entity_id: str, state_obj: Any, service_start: dict[str, Any] | None
) -> bool:
    """Return True if entity is climate, slot has hvac_mode, and it differs from current hvac_mode (so we should apply slot).
    For climate, the set mode is in attributes.hvac_mode (e.g. 'cool', 'heat'), not state (state is operation: 'cooling', 'heating', 'idle')."""
    if not service_start or not isinstance(service_start.get("value"), dict):
        return False
    domain = entity_id.split(".")[0] if "." in entity_id else ""
    if domain != "climate":
        return False
    slot_mode = service_start["value"].get("hvac_mode")
    if slot_mode is None or (isinstance(slot_mode, str) and not slot_mode.strip()):
        return False
    if state_obj is None:
        return True  # unknown state, apply slot
    attrs = getattr(state_obj, "attributes", None) or {}
    current = (attrs.get("hvac_mode") or getattr(state_obj, "state", None) or "")
    current = str(current).strip().lower()
    if current in ("unavailable", "unknown", ""):
        return True
    return str(slot_mode).strip().lower() != current


class SchedulerCoordinator:
    """Coordinator for scheduler logic.
    
    Manages multiple entities, each item can control a different switch entity.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        self.hass = hass
        self.entry = entry
        
        # State tracking per entity
        # Key: entity_id, Value: dict with state info
        self._entity_states: dict[str, dict[str, Any]] = {}
        
        # Per-entity timers (each entity has its own next transition and cancel callback)
        self._entity_next_transition: dict[str, datetime] = {}
        self._entity_cancel_timers: dict[str, CALLBACK_TYPE] = {}
        self._cancel_state_listeners: dict[str, CALLBACK_TYPE] = {}
        
        # Listeners for updates
        self._listeners: list[CALLBACK_TYPE] = []
        
        # Track last notification time to prevent spam
        self._last_notify_time: float = 0.0
        
        # Max runtime monitoring
        # Key: entity_id, Value: cancel function for auto-shutoff timer
        self._max_runtime_timers: dict[str, CALLBACK_TYPE] = {}
        # Key: entity_id, Value: moment the limit of the current run is reached
        self._max_runtime_deadlines: dict[str, datetime] = {}

        # When the current run of each entity began. Kept while the entity is unreachable, so a lost
        # connection does not restart the max runtime; removed when the entity reports off.
        self._run_started: dict[str, datetime] = {}
        # The same, but only for runs whose switch from off to on was really seen (not after a restart)
        self._seen_turning_on: dict[str, datetime] = {}

        # Turn-offs waiting for the entity to report off: {entity_id: {service, attempt, cancel}}
        self._pending_off: dict[str, dict[str, Any]] = {}

        # Delayed startup checks, cancelled on stop
        self._startup_check_cancels: list[CALLBACK_TYPE] = []
        
        # Expected turn-off time shown by the cards: earliest of slot end, button end and max runtime
        # Key: entity_id, Value: Unix timestamp in ms
        self._max_runtime_turn_off_times: dict[str, int] = {}

        # Button-card turn-off timers (run for / recirculation): server-side so they fire after app close
        # Key: entity_id, Value: cancel callback for async_call_later
        self._button_turn_off_cancels: dict[str, CALLBACK_TYPE] = {}
        # When each button was last pressed, and the delayed checks whether its device is still off
        self._button_pressed_at: dict[str, datetime] = {}
        self._button_check_cancels: dict[str, CALLBACK_TYPE] = {}

        # Skip turn-on on first reschedule after startup (prevents boiler turning on after HA restart)
        self._cold_start: bool = True

        # Last run per entity (for status card): {entity_id: {started_at_iso, ended_at_iso, duration_minutes}}
        self._entity_last_run: dict[str, dict[str, Any]] = {}
        # Persist last runs so "Latest activity" survives HA restart
        self._last_runs_store: Store[dict[str, dict[str, Any]]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_LAST_RUNS_PREFIX}_{entry.entry_id}"
        )

    @property
    def is_enabled(self) -> bool:
        """Return if scheduler is enabled."""
        return self.entry.options.get("enabled", True)

    def _get_entity_max_runtime(self) -> dict[str, int]:
        """Return {entity_id: max_minutes} from sub-entries (new) with fallback to options (backward compat)."""
        from .config_flow import SUBENTRY_TYPE_ENTITY_MAX_RUNTIME
        subentries = getattr(self.entry, "subentries", {}) or {}
        if subentries:
            result: dict[str, int] = {}
            for subentry in subentries.values():
                if subentry.subentry_type != SUBENTRY_TYPE_ENTITY_MAX_RUNTIME:
                    continue
                eid = str(subentry.data.get("entity_id") or "").strip()
                try:
                    mins = int(subentry.data.get("max_minutes", 0))
                except (TypeError, ValueError):
                    mins = 0
                if eid and mins > 0:
                    result[eid] = mins
            if result:
                return result
        # Backward compat: read from options dict
        raw = self.entry.options.get(CONF_ENTITY_MAX_RUNTIME, {}) or {}
        return {str(k): int(v) for k, v in raw.items() if v and int(v) > 0}

    @property
    def items(self) -> list[dict[str, Any]]:
        """Return schedule items."""
        return self.entry.options.get("items", [])

    @property
    def next_transition(self) -> datetime | None:
        """Return next transition time (earliest across all entities, for bridge sensor)."""
        if not self._entity_next_transition:
            return None
        return min(self._entity_next_transition.values())

    def get_next_start(self, entity_id: str | None = None) -> tuple[datetime | None, int | None]:
        """Get next start time and duration for enabled items.
        
        Args:
            entity_id: If provided, only return next start for this entity.
                      If None, return earliest across all entities.
        
        Returns:
            Tuple of (next_start_datetime, duration_minutes) or (None, None)
        """
        if not self.is_enabled:
            return (None, None)
        
        now = dt_util.now()
        candidates = []
        
        # Find all next start times for enabled items
        for item in self.items:
            if not item.get(ITEM_ENABLED, True):
                continue
            
            # Filter by entity_id if specified
            item_entity = item.get(ITEM_ENTITY_ID)
            if entity_id and item_entity != entity_id:
                continue
            
            if not item_entity:
                continue  # Skip items without entity_id
            
            next_start = self._calculate_next_start(item, now)
            if next_start:
                duration = _item_duration_minutes(item)
                candidates.append((next_start, duration, item_entity))
        
        if not candidates:
            return (None, None)
        
        # Return earliest start time with its duration
        next_start, duration, _ = min(candidates, key=lambda x: x[0])
        return (next_start, duration)

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Add a listener for state changes."""
        self._listeners.append(listener)

        @callback
        def remove_listener() -> None:
            self._listeners.remove(listener)

        return remove_listener

    @callback
    def _notify_listeners(self) -> None:
        """Notify all listeners of state change."""
        # Throttle notifications to prevent infinite loops (max 1 per second)
        import time
        now = time.time()
        if now - self._last_notify_time < 1.0:
            return  # Skip if notified less than 1 second ago
        self._last_notify_time = now
        self._do_notify_listeners()

    @callback
    def _do_notify_listeners(self) -> None:
        """Notify all listeners (no throttle). Use when bridge must update immediately (e.g. active_buttons)."""
        try:
            for listener in self._listeners:
                try:
                    listener()
                except Exception as e:
                    _LOGGER.error("Error in listener callback: %s", e)
        except Exception as e:
            _LOGGER.error("Error notifying listeners: %s", e)

    @callback
    def notify_listeners_immediate(self) -> None:
        """Force immediate notification (e.g. after set_active_button so UI gets new active_buttons)."""
        self._do_notify_listeners()

    async def _async_load_last_runs(self) -> None:
        """Load persisted last runs so Latest activity survives HA restart."""
        try:
            data = await self._last_runs_store.async_load()
            if data and isinstance(data, dict):
                self._entity_last_run.update(data)
        except Exception:
            pass

    async def _async_save_last_runs(self) -> None:
        """Persist last runs to store."""
        try:
            await self._last_runs_store.async_save(dict(self._entity_last_run))
        except Exception as e:
            _LOGGER.warning("Could not save last runs to store: %s", e)

    def _get_tracked_entity_ids_for_last_run(self) -> set[str]:
        """Entity IDs we track for Latest activity (items, entity_max_runtime, active_buttons, already in store)."""
        entity_ids = set()
        for item in self.items:
            eid = item.get(ITEM_ENTITY_ID)
            if eid:
                entity_ids.add(eid)
        entity_max_runtime = self._get_entity_max_runtime()
        for eid in entity_max_runtime:
            if eid and entity_max_runtime.get(eid, 0) > 0:
                entity_ids.add(eid)
        for eid in self.entry.options.get(STORAGE_ACTIVE_BUTTONS, {}) or {}:
            if eid:
                entity_ids.add(eid)
        for eid in self._entity_last_run:
            if eid:
                entity_ids.add(eid)
        return entity_ids

    def _last_run_from_states(self, entity_id: str, states: list) -> bool:
        """Find last on->off in states (chronological), set _entity_last_run[entity_id]. Return True if set."""
        if not states:
            return False
        for i in range(len(states) - 1, 0, -1):
            st_end = states[i]
            st_start = states[i - 1]
            if not _entity_state_is_on(entity_id, st_end) and _entity_state_is_on(entity_id, st_start):
                try:
                    ended_at = dt_util.as_utc(st_end.last_changed)
                    started_at = dt_util.as_utc(st_start.last_changed)
                    duration_seconds = max(0, int((ended_at - started_at).total_seconds()))
                    duration_minutes = duration_seconds // 60
                    self._entity_last_run[entity_id] = {
                        "started_at": started_at.isoformat(),
                        "ended_at": ended_at.isoformat(),
                        "duration_minutes": duration_minutes,
                        "duration_seconds": duration_seconds,
                    }
                    return True
                except Exception:
                    pass
                break
        return False

    async def _async_refresh_last_runs_from_history(self) -> None:
        """Refresh last_run from recorder history once at integration start.
        For each tracked entity request history 7d then 30d; take last on->off (started_at, ended_at, duration).
        """
        from homeassistant.components.recorder import get_instance

        entity_ids = self._get_tracked_entity_ids_for_last_run()
        if not entity_ids:
            return
        now = dt_util.utcnow()
        instance = get_instance(self.hass)

        def _state_changes(eid: str, start_ts: datetime, end_ts: datetime):
            return recorder_history.state_changes_during_period(
                self.hass,
                start_ts,
                end_ts,
                eid,
                include_start_time_state=True,
                no_attributes=True,
            ).get(eid, [])

        updated = False
        for entity_id in entity_ids:
            try:
                start_7 = now - timedelta(days=7)
                states = await instance.async_add_executor_job(_state_changes, entity_id, start_7, now)
                if self._last_run_from_states(entity_id, states):
                    updated = True
                    continue
                start_30 = now - timedelta(days=30)
                states = await instance.async_add_executor_job(_state_changes, entity_id, start_30, now)
                if self._last_run_from_states(entity_id, states):
                    updated = True
            except Exception:
                pass
        if updated:
            self.notify_listeners_immediate()  # So bridge/card get latest activity right away (no throttle)
            await self._async_save_last_runs()

    async def async_start(self) -> None:
        """Start the scheduler."""
        try:
            await self._async_load_last_runs()
            # Get all unique entity_ids from items, entity_max_runtime, and active_buttons
            # (max_runtime: when turned on outside schedule; active_buttons: e.g. recirculation-only entities for last_run)
            entity_ids = set()
            for item in self.items:
                entity_id = item.get(ITEM_ENTITY_ID)
                if entity_id:
                    entity_ids.add(entity_id)
            entity_max_runtime = self._get_entity_max_runtime()
            for entity_id in entity_max_runtime:
                if entity_id and entity_max_runtime.get(entity_id, 0) > 0:
                    entity_ids.add(entity_id)
            for entity_id in self.entry.options.get(STORAGE_ACTIVE_BUTTONS, {}):
                if entity_id:
                    entity_ids.add(entity_id)
            for entity_id in self._entity_last_run:
                if entity_id:
                    entity_ids.add(entity_id)
            
            # Listen to switch state changes for all entities
            if entity_ids:
                self._cancel_state_listeners = {}
                for entity_id in entity_ids:
                    try:
                        self._cancel_state_listeners[entity_id] = async_track_state_change_event(
                            self.hass,
                            [entity_id],
                            self._handle_switch_state_change,
                        )
                        # Initialize state tracking
                        self._entity_states[entity_id] = {
                            "scheduler_controlled_on": False,
                        }
                    except Exception as e:
                        _LOGGER.error("Error setting up listener for %s: %s", entity_id, e)
            
            # Initial schedule calculation
            await self._async_reschedule()

            # Restore button turn-off timers (run for / recirculation) from active_buttons
            self._restore_button_turn_off_timers()

            # Entities that are already on get their max runtime timer. Repeated later because
            # some states are restored after the integration has started.
            self._sync_max_runtime_monitors()

            @callback
            def _check_again(_now: datetime) -> None:
                self._sync_max_runtime_monitors()

            self._startup_check_cancels = [
                async_call_later(self.hass, delay, _check_again) for delay in (5.0, 30.0)
            ]
            # Latest activity: one refresh from history at start only
            await self._async_refresh_last_runs_from_history()
        except Exception as e:
            _LOGGER.error("Error starting scheduler: %s", e, exc_info=True)
            # Don't re-raise - allow HA to continue

    async def async_stop(self) -> None:
        """Stop the scheduler."""
        # Cancel all per-entity timers
        for entity_id in list(self._entity_cancel_timers.keys()):
            cancel = self._entity_cancel_timers.pop(entity_id, None)
            if cancel:
                cancel()
        self._entity_next_transition.clear()

        for cancel in self._startup_check_cancels:
            cancel()
        self._startup_check_cancels = []

        for entity_id in list(self._pending_off):
            self._cancel_pending_off(entity_id)

        # Cancel all max runtime timers
        for entity_id in list(self._max_runtime_timers.keys()):
            self._stop_max_runtime_monitor(entity_id)
        
        # Cancel all button turn-off timers
        for eid in list(self._button_turn_off_cancels.keys()):
            self._cancel_button_turn_off(eid)
        for cancel in self._button_check_cancels.values():
            cancel()
        self._button_check_cancels.clear()

        # Cancel all state listeners
        for cancel_listener in self._cancel_state_listeners.values():
            if cancel_listener:
                cancel_listener()
        self._cancel_state_listeners.clear()
        self._entity_states.clear()
        self._run_started.clear()
        self._seen_turning_on.clear()

    async def async_reload(self) -> None:
        """Reload scheduler after config change (options, items, entity_max_runtime, active_buttons)."""
        # Restore button turn-off timers from active_buttons (so they survive app close)
        self._restore_button_turn_off_timers()
        
        await self._async_reschedule(skip_enforce=True)

        # Limits may have been added, changed or removed, and a deleted slot or a disabled scheduler
        # no longer turns the entity off. Timers count from the start of the run, so they do not restart.
        self._sync_max_runtime_monitors()

    @callback
    def _handle_switch_state_change(self, event) -> None:
        """Handle switch state change."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        
        if new_state is None:
            return
        entity_id = new_state.entity_id
        old_was_on = _entity_state_is_on(entity_id, old_state) if old_state else False
        new_is_on = _entity_state_is_on(entity_id, new_state)

        # After unknown/unavailable: if device reports 'off', send turn_off once to ensure relay is really off
        old_was_unknown = (
            old_state is not None
            and str(getattr(old_state, "state", "") or "").lower() in ("unknown", "unavailable")
        )
        new_state_str = str(getattr(new_state, "state", "") or "").lower()
        if old_was_unknown and new_state_str == "off":
            domain = entity_id.split(".")[0] if "." in entity_id else "switch"
            if self.hass.services.has_service(domain, "turn_off"):
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        domain, "turn_off", {"entity_id": entity_id}, blocking=False
                    )
                )

        if _entity_is_unreachable(new_state):
            # Not a turn-off: keep the run, its max runtime, the button timer and any pending turn-off
            return

        if new_is_on:
            if not old_was_on:
                # Turned on, or back after a lost connection
                self._entity_states.setdefault(entity_id, {})["blocked_until"] = None
                if old_state is not None and not _entity_is_unreachable(old_state):
                    self._seen_turning_on[entity_id] = dt_util.as_utc(new_state.last_changed)
            self._sync_max_runtime_monitor(entity_id)
            if not old_was_on and entity_id in self._pending_off:
                # It was due to be turned off while unreachable
                self._pending_off[entity_id]["attempt"] = 0
                self.hass.async_create_task(self._async_send_pending_off(entity_id))
        else:
            self._seen_turning_on.pop(entity_id, None)
            run_started = self._run_started.pop(entity_id, None)
            if run_started is None and old_was_on:
                run_started = dt_util.as_utc(old_state.last_changed)
            self._cancel_pending_off(entity_id)
            self._stop_max_runtime_monitor(entity_id)
            if run_started is not None:
                self.release_active_button(entity_id)
            # Latest activity: update from state_changed (same event source as Logbook). Only this entity_id is tracked;
            # if an external button toggles another entity (e.g. input_boolean), add that entity to scheduler config.
            if run_started is not None:
                try:
                    ended_at = dt_util.as_utc(new_state.last_changed)
                    duration_seconds = max(0, int((ended_at - run_started).total_seconds()))
                    self._entity_last_run[entity_id] = {
                        "started_at": run_started.isoformat(),
                        "ended_at": ended_at.isoformat(),
                        "duration_minutes": duration_seconds // 60,
                        "duration_seconds": duration_seconds,
                    }
                    self.notify_listeners_immediate()
                    self.hass.async_create_task(self._async_save_last_runs())
                except Exception:
                    pass
            # If it was turned off while a schedule slot is currently active,
            # block re-enabling until the slot ends (prevents "stuck ON" and
            # enforces max_runtime priority over schedule).
            try:
                now = dt_util.now()
                items_for_entity = [
                    item for item in self.items
                    if item.get(ITEM_ENTITY_ID) == entity_id and item.get(ITEM_ENABLED, True)
                ]
                winning_item = self._get_winning_active_item(items_for_entity, now)
                # An "off" that ended no run (device back after a restart or a lost connection) is not a
                # turn-off. A slot without duration stays blocked: it is not started late.
                if winning_item and (run_started is not None or _item_duration_minutes(winning_item) is None):
                    # A slot without duration counts as active until midnight
                    slot_end = self._calculate_item_end(winning_item, now) or (
                        dt_util.start_of_local_day(now) + timedelta(days=1)
                    )
                    entity_state = self._entity_states.get(entity_id, {"scheduler_controlled_on": False})
                    entity_state["blocked_until"] = slot_end
                    entity_state["blocked_at"] = now
                    self._entity_states[entity_id] = entity_state
            except Exception:
                pass
            if entity_id in self._entity_states:
                self._entity_states[entity_id]["scheduler_controlled_on"] = False

        # On any state_changed for this entity, run reschedule/enforce so _max_runtime_turn_off_times
        # and per-entity timer are updated (e.g. after unknown→on we need enforce to set turn-off time).
        self.hass.async_create_task(self._async_reschedule_entity(entity_id))

    async def _async_reschedule(self, skip_enforce: bool = False) -> None:
        """Recalculate and reschedule next transition.
        
        skip_enforce: If True, only recalc next transition and set timer; do not call service_start/service_end.
                      Use when config changed (user toggled slots) — boiler on/off only on timer fire.
        """
        try:
            # A slot start or end that is due right now, but whose timer has not fired yet, must not get lost
            due = [eid for eid, when in self._entity_next_transition.items() if when <= dt_util.now()]

            # Cancel all per-entity timers (will be re-set per entity below)
            for entity_id in list(self._entity_cancel_timers.keys()):
                cancel = self._entity_cancel_timers.pop(entity_id, None)
                if cancel:
                    cancel()
            self._entity_next_transition.clear()

            # Also while disabled: max runtime and button timers rely on state changes
            current_entity_ids = self._get_tracked_entity_ids_for_last_run() | set(self._pending_off)
            for entity_id in current_entity_ids - set(self._cancel_state_listeners):
                self._cancel_state_listeners[entity_id] = async_track_state_change_event(
                    self.hass,
                    [entity_id],
                    self._handle_switch_state_change,
                )
                self._entity_states.setdefault(entity_id, {"scheduler_controlled_on": False})

            if not self.is_enabled:
                self._notify_listeners()
                return
            
            now = dt_util.now()
            
            # Read fresh items from entry (not cached)
            current_items = self.items  # This reads from entry.options.get("items", [])
            
            # Group items by entity_id
            items_by_entity: dict[str, list[dict[str, Any]]] = {}
            for item in current_items:
                entity_id = item.get(ITEM_ENTITY_ID)
                if not entity_id:
                    continue
                if entity_id not in items_by_entity:
                    items_by_entity[entity_id] = []
                items_by_entity[entity_id].append(item)
            
            # Remove listeners for entities no longer in config; turn off if currently on (we controlled by schedule)
            for entity_id in set(self._cancel_state_listeners) - current_entity_ids:
                if _entity_state_is_on(entity_id, self.hass.states.get(entity_id)):
                    self.hass.async_create_task(self._async_request_off(entity_id))
                self._run_started.pop(entity_id, None)
                if entity_id in self._cancel_state_listeners:
                    self._cancel_state_listeners[entity_id]()
                    del self._cancel_state_listeners[entity_id]
                if entity_id in self._entity_states:
                    del self._entity_states[entity_id]
            
            # Process each entity independently: enforce state and set per-entity timer
            for entity_id, entity_items in items_by_entity.items():
                winning_item = self._get_winning_active_item(entity_items, now)
                should_be_on = self._winning_item_wants_on(entity_id, winning_item)
                active_items = self._get_active_items_for_entity(entity_items, now)

                if not skip_enforce:
                    await self._async_enforce_switch_state(entity_id, should_be_on, entity_items)

                # Schedule this entity's next transition (per-entity timer)
                next_transition = self._calculate_next_transition_for_entity(entity_items, now, active_items)
                if next_transition:
                    delay = next_transition.timestamp() - now.timestamp()  # real seconds, also across a clock change
                    self._entity_next_transition[entity_id] = next_transition
                    
                    if delay <= 0:
                        self.hass.async_create_task(self._async_handle_entity_transition(entity_id))
                    elif delay < 1.0:
                        self._entity_cancel_timers[entity_id] = async_call_later(
                            self.hass, 1.0, self._make_entity_transition_callback(entity_id)
                        )
                    else:
                        self._entity_cancel_timers[entity_id] = async_call_later(
                            self.hass, delay, self._make_entity_transition_callback(entity_id)
                        )
            
            if skip_enforce:
                for entity_id in due:
                    self.hass.async_create_task(self._async_handle_entity_transition(entity_id))

            # Notify listeners (entities)
            self._notify_listeners()

            # After first reschedule (startup), allow turn-on on next transition
            self._cold_start = False
            
        except Exception as e:
            _LOGGER.error("Error in _async_reschedule: %s", e, exc_info=True)
            # Don't re-raise - allow HA to continue

    async def _async_apply_climate_service_start(
        self, entity_id: str, service_start: dict[str, Any]
    ) -> None:
        """Apply climate slot: set_hvac_mode, then optionally set_temperature and set_fan_mode."""
        value = dict(service_start.get("value") or {})
        hvac_mode = value.get("hvac_mode")
        if hvac_mode is not None:
            await self.hass.services.async_call(
                "climate", "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": hvac_mode},
                blocking=True,
            )
        temperature = value.get("temperature")
        if temperature is not None:
            try:
                await self.hass.services.async_call(
                    "climate", "set_temperature",
                    {"entity_id": entity_id, "temperature": float(temperature)},
                    blocking=True,
                )
            except Exception as e:
                _LOGGER.warning("Failed to set_temperature for %s: %s", entity_id, e)
        fan_mode = value.get("fan_mode")
        if fan_mode is not None and str(fan_mode).strip():
            try:
                await self.hass.services.async_call(
                    "climate", "set_fan_mode",
                    {"entity_id": entity_id, "fan_mode": str(fan_mode).strip()},
                    blocking=True,
                )
            except Exception as e:
                _LOGGER.warning("Failed to set_fan_mode for %s: %s", entity_id, e)

    async def _async_enforce_switch_state(
        self,
        entity_id: str,
        should_be_on: bool,
        items: list[dict[str, Any]],
        *,
        at_slot_transition: bool = False,
    ) -> None:
        """Enforce the switch state based on schedule for a specific entity using service_start/service_end.
        at_slot_transition: True when called from timer at slot start/end — allows turn-on even on first run (no cold-start skip).
        """
        try:
            switch_state = self.hass.states.get(entity_id)
            if (
                self._cold_start
                and not should_be_on
                and _entity_is_unreachable(switch_state)
                and not self._get_button_end(entity_id)
            ):
                # The device appears later, maybe still on: turn it off then
                await self._async_request_off(entity_id)
                return
            if not switch_state:
                _LOGGER.warning(
                    "Entity %s not found. Please check:\n"
                    "1. Entity ID is correct\n"
                    "2. Entity is registered in Home Assistant\n"
                    "3. For test entities, create them via Settings → Devices & Services → Helpers",
                    entity_id
                )
                return
            
            domain = entity_id.split(".")[0] if "." in entity_id else "switch"
            # Unreachable during a run counts as on, so a slot that ends meanwhile still turns it off
            is_on = self._get_run_start(entity_id) is not None

            entity_state = self._entity_states.get(entity_id, {})
            scheduler_controlled = entity_state.get("scheduler_controlled_on", False)

            # If schedule wants it ON, but we are within a "blocked until" window,
            # do not re-enable until that time passes — unless we're at the START of a new slot (timer just fired).
            if should_be_on:
                blocked_until = entity_state.get("blocked_until")
                if blocked_until:
                    now = dt_util.now()
                    if now < blocked_until:
                        # Check if we're at the start of a new slot (within 60s of any active item start).
                        # The slot during which it was turned off is not new.
                        blocked_at = entity_state["blocked_at"]
                        at_new_slot_start = False
                        for item in items:
                            if not self._is_item_active(item, now):
                                continue
                            time_str = item.get(ITEM_TIME)
                            duration_min = _item_duration_minutes(item)
                            weekdays = item.get(ITEM_WEEKDAYS, [])
                            if not time_str or not weekdays:
                                continue
                            match = TIME_PATTERN.match(time_str)
                            if not match:
                                continue
                            start_dt = now.replace(
                                hour=int(match.group(1)),
                                minute=int(match.group(2)),
                                second=0,
                                microsecond=0,
                            )
                            if now.weekday() not in weekdays:
                                continue
                            duration_min = _item_duration_minutes(item)
                            if start_dt > blocked_at and 0 <= (now - start_dt).total_seconds() < 60:
                                at_new_slot_start = True
                                break
                        if at_new_slot_start:
                            entity_state["blocked_until"] = None
                            self._entity_states[entity_id] = entity_state
                        else:
                            return
                    else:
                        # Block expired, clear it
                        entity_state["blocked_until"] = None
                        self._entity_states[entity_id] = entity_state
            else:
                # When schedule is not active, clear any leftover block
                if entity_state.get("blocked_until"):
                    entity_state["blocked_until"] = None
                    self._entity_states[entity_id] = entity_state
            
            # Use the winning (latest-start) active slot only — it overrides any overlapping earlier slot
            now = dt_util.now()
            winning_item = self._get_winning_active_item(items, now)
            service_start = winning_item.get(ITEM_SERVICE_START) if winning_item else None
            service_end = winning_item.get(ITEM_SERVICE_END) if winning_item else None
            if not winning_item:
                for item in items or []:
                    if ITEM_SERVICE_START in item:
                        service_start = item.get(ITEM_SERVICE_START)
                        service_end = item.get(ITEM_SERVICE_END)
                        break

            if not service_start:
                _LOGGER.warning("Missing service_start for %s, skipping", entity_id)
                return

            # On cold start (HA restart), always send turn_on or turn_off based on schedule
            # (no entity state check) to recover from crashes where the relay stayed on.
            if self._cold_start:
                # Slots without duration should NOT be turned on at startup — treat as off
                if should_be_on and winning_item and _item_duration_minutes(winning_item) is None:
                    should_be_on = False
                if should_be_on:
                    await self._async_start_slot(entity_id, service_start)
                elif self._get_button_end(entity_id):
                    pass  # "Run for" goes on after the restart
                elif is_on:
                    await self._async_end_slot(entity_id, service_end)
                else:
                    await self._async_call_slot_service(
                        entity_id, service_end or {"name": f"{domain}.{SERVICE_TURN_OFF}"}
                    )
                return

            if should_be_on:
                if not is_on:
                    # On cold start (after HA restart), do not turn on - wait for next transition.
                    # Exception: when at_slot_transition (timer fired at slot start), always turn on so Cool slot turns on AC.
                    if self._cold_start and not at_slot_transition:
                        return
                    await self._async_start_slot(entity_id, service_start)
                    return

                if self._is_max_runtime_reached(entity_id):
                    await self._async_request_off(entity_id, service_end)
                    return

                # The slot keeps it on, so an earlier slot's unconfirmed turn-off no longer applies
                self._cancel_pending_off(entity_id)
                if _climate_slot_mode_differs_from_current(entity_id, switch_state, service_start):
                    await self._async_start_slot(entity_id, service_start)
                    return
                if not scheduler_controlled:
                    entity_state["scheduler_controlled_on"] = True
                    self._entity_states[entity_id] = entity_state
                self._refresh_turn_off_time(entity_id)
                self._shorten_active_button(entity_id)

            elif not is_on:
                # Nothing left to end, also when the slot's turn-on was lost
                entity_state["scheduler_controlled_on"] = False

            elif entity_id not in self._pending_off:
                # Need to turn off when: scheduler_controlled, or just past slot end (recovery), or winning slot wants off
                now = dt_util.now()
                if winning_item is not None:
                    await self._async_request_off(entity_id, service_end)
                elif self._get_button_end(entity_id):
                    # The slot is over, but "Run for" is not: its own timer ends the run
                    if scheduler_controlled:
                        entity_state["scheduler_controlled_on"] = False
                        self._refresh_turn_off_time(entity_id)
                elif scheduler_controlled:
                    await self._async_end_slot(entity_id, service_end)
                elif (
                    not service_end or _service_turns_off(service_end)
                ) and self._is_just_after_slot_end(
                    items, now, RECOVERY_AFTER_SLOT_END_SECONDS, self._seen_turning_on.get(entity_id)
                ):
                    await self._async_request_off(entity_id, service_end)
        except Exception as e:
            _LOGGER.error("Error enforcing switch state for %s: %s", entity_id, e, exc_info=True)
            # Don't re-raise - allow scheduler to continue

    async def _async_call_slot_service(self, entity_id: str, service: dict[str, Any]) -> bool:
        """Call a slot's service for its own entity. Return False (and log) if it is not allowed or fails."""
        try:
            domain, method, data = resolve_slot_service(entity_id, service)
            await self.hass.services.async_call(domain, method, data, blocking=True)
        except Exception as e:
            _LOGGER.error("Failed to call slot service for %s: %s", entity_id, e)
            return False
        return True

    async def _async_start_slot(self, entity_id: str, service_start: dict[str, Any]) -> None:
        """Apply service_start and mark the run as controlled by the schedule."""
        self._cancel_pending_off(entity_id)
        # Set before the call so state_changed sees it immediately
        self._entity_states.setdefault(entity_id, {})["scheduler_controlled_on"] = True
        if entity_id.split(".")[0] == "climate":
            try:
                await self._async_apply_climate_service_start(entity_id, service_start)
            except Exception as e:
                _LOGGER.error("Failed to call service_start for %s: %s", entity_id, e)
        else:
            await self._async_call_slot_service(entity_id, service_start)
        self._refresh_turn_off_time(entity_id)

    async def _async_end_slot(self, entity_id: str, service_end: dict[str, Any] | None) -> None:
        """Apply service_end. A turn-off is repeated until confirmed; anything else is sent once."""
        if service_end and not _service_turns_off(service_end):
            # Released before the call: the state change it causes must not end the slot again
            entity_state = self._entity_states.setdefault(entity_id, {})
            entity_state["scheduler_controlled_on"] = False
            if await self._async_call_slot_service(entity_id, service_end):
                return
        await self._async_request_off(entity_id, service_end)

    async def _async_request_off(self, entity_id: str, service: dict[str, Any] | None = None) -> None:
        """Turn the entity off and repeat with growing pauses until it reports off.

        service: the slot's service_end; used only if it turns the entity off, else <domain>.turn_off.
        """
        if entity_id in self._pending_off:
            return
        self._entity_states.setdefault(entity_id, {})["scheduler_controlled_on"] = False
        target = None
        if service and _service_turns_off(service):
            try:
                target = resolve_slot_service(entity_id, service)
            except ValueError as e:
                _LOGGER.error("%s; using turn_off instead", e)
        if target is None:
            target = (entity_id.split(".")[0], SERVICE_TURN_OFF, {"entity_id": entity_id})
        self._pending_off[entity_id] = {"service": target, "attempt": 0, "cancel": None}
        await self._async_send_pending_off(entity_id)

    async def _async_send_pending_off(self, entity_id: str) -> None:
        """Send a pending turn-off unless the entity is already off, and plan the next check."""
        pending = self._pending_off.get(entity_id)
        if pending is None:
            return
        if self._clear_pending_off_if_confirmed(entity_id):
            return
        state = self.hass.states.get(entity_id)
        if state is None and pending["attempt"] >= TURN_OFF_GIVE_UP_MISSING_ATTEMPTS:
            self._cancel_pending_off(entity_id)
            return

        async def _check(_now: datetime) -> None:
            pending["cancel"] = None
            await self._async_send_pending_off(entity_id)

        # Planned before the call: the call may take long, fail, or confirm at once
        if pending["cancel"]:
            pending["cancel"]()
        delay = min(TURN_OFF_RETRY_MIN_SECONDS * 2 ** min(pending["attempt"], 10), TURN_OFF_RETRY_MAX_SECONDS)
        pending["attempt"] += 1
        pending["cancel"] = async_call_later(self.hass, delay, _check)

        if _entity_is_unreachable(state):
            return  # Sent as soon as it is back (see _handle_switch_state_change)
        if pending["attempt"] > 1:
            _LOGGER.warning("%s is still on, repeating turn-off (attempt %d)", entity_id, pending["attempt"])
        domain, method, data = pending["service"]
        try:
            await self.hass.services.async_call(domain, method, data, blocking=True)
        except Exception as e:
            _LOGGER.warning("Turn-off of %s failed, will retry: %s", entity_id, e)
        self._clear_pending_off_if_confirmed(entity_id)

    def _clear_pending_off_if_confirmed(self, entity_id: str) -> bool:
        """Drop the pending turn-off if the entity reports off. Return True if it does."""
        state = self.hass.states.get(entity_id)
        if _entity_is_unreachable(state) or _entity_state_is_on(entity_id, state):
            return False
        self._cancel_pending_off(entity_id)
        return True

    def _cancel_pending_off(self, entity_id: str) -> None:
        """Stop repeating a turn-off."""
        pending = self._pending_off.pop(entity_id, None)
        if pending and pending["cancel"]:
            pending["cancel"]()

    def _shorten_active_button(self, entity_id: str) -> None:
        """If the entity will be turned off before the button's own end, show that on the button."""
        turn_off_ms = self._max_runtime_turn_off_times.get(entity_id)
        button = (self.entry.options.get(STORAGE_ACTIVE_BUTTONS) or {}).get(entity_id)
        if turn_off_ms is None or not button:
            return
        timer_end = button.get("timer_end", 0)
        if timer_end and turn_off_ms >= int(timer_end):
            return
        remaining_min = int((turn_off_ms / 1000 - dt_util.utcnow().timestamp()) // 60)
        active_buttons = {
            **self.entry.options[STORAGE_ACTIVE_BUTTONS],
            entity_id: {**button, "timer_end": turn_off_ms, "duration": remaining_min},
        }
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, STORAGE_ACTIVE_BUTTONS: active_buttons}
        )

    def _make_entity_transition_callback(self, entity_id: str):
        """Return an async callback for async_call_later that handles this entity's transition."""
        async def _cb(fire_time: datetime) -> None:
            await self._async_handle_entity_transition(entity_id)
        return _cb

    async def _async_handle_entity_transition(self, entity_id: str) -> None:
        """Handle scheduled transition for a single entity (its timer fired)."""
        now = dt_util.now()
        items_for_entity = [i for i in self.items if i.get(ITEM_ENTITY_ID) == entity_id]
        if not items_for_entity:
            return
        winning_item = self._get_winning_active_item(items_for_entity, now)
        should_be_on = self._winning_item_wants_on(entity_id, winning_item)
        await self._async_enforce_switch_state(
            entity_id, should_be_on, items_for_entity, at_slot_transition=True
        )
        await self._async_reschedule_entity(entity_id, skip_enforce=True)

    async def _async_reschedule_entity(self, entity_id: str, skip_enforce: bool = False) -> None:
        """Reschedule only this entity's timer (and optionally enforce its state)."""
        try:
            if not self.is_enabled:
                return
            items_for_entity = [i for i in self.items if i.get(ITEM_ENTITY_ID) == entity_id]
            if not items_for_entity:
                cancel = self._entity_cancel_timers.pop(entity_id, None)
                if cancel:
                    cancel()
                self._entity_next_transition.pop(entity_id, None)
                self._notify_listeners()
                return
            now = dt_util.now()
            winning_item = self._get_winning_active_item(items_for_entity, now)
            should_be_on = self._winning_item_wants_on(entity_id, winning_item)
            active_items = self._get_active_items_for_entity(items_for_entity, now)
            if not skip_enforce:
                await self._async_enforce_switch_state(entity_id, should_be_on, items_for_entity)
            next_transition = self._calculate_next_transition_for_entity(items_for_entity, now, active_items)
            cancel = self._entity_cancel_timers.pop(entity_id, None)
            if cancel:
                cancel()
            self._entity_next_transition.pop(entity_id, None)
            if next_transition:
                delay = next_transition.timestamp() - now.timestamp()  # real seconds, also across a clock change
                self._entity_next_transition[entity_id] = next_transition
                if delay <= 0:
                    self.hass.async_create_task(self._async_handle_entity_transition(entity_id))
                elif delay < 1.0:
                    self._entity_cancel_timers[entity_id] = async_call_later(
                        self.hass, 1.0, self._make_entity_transition_callback(entity_id)
                    )
                else:
                    self._entity_cancel_timers[entity_id] = async_call_later(
                        self.hass, delay, self._make_entity_transition_callback(entity_id)
                    )
            self._notify_listeners()
        except Exception as e:
            _LOGGER.error("Error rescheduling entity %s: %s", entity_id, e, exc_info=True)

    def _get_active_items(self, now: datetime) -> list[dict[str, Any]]:
        """Get currently active schedule items across all entities."""
        active = []
        
        for item in self.items:
            if not item.get(ITEM_ENABLED, True):
                continue
            
            if self._is_item_active(item, now):
                active.append(item)
        
        return active
    
    def _get_active_items_for_entity(self, items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        """Get currently active schedule items for a specific entity."""
        active = []
        
        for item in items:
            if not item.get(ITEM_ENABLED, True):
                continue
            
            if self._is_item_active(item, now):
                active.append(item)
        
        return active

    def _get_item_start_dt(self, item: dict[str, Any], now: datetime) -> datetime | None:
        """Return the start datetime of the current occurrence if the item is active at now; else None."""
        time_str = item.get(ITEM_TIME)
        duration = _item_duration_minutes(item)
        weekdays = item.get(ITEM_WEEKDAYS, [])

        if not time_str or not weekdays:
            return None
        match = TIME_PATTERN.match(time_str)
        if not match:
            return None
        hour = int(match.group(1))
        minute = int(match.group(2))

        if now.weekday() in weekdays:
            start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if duration is None:
                end_dt = now.replace(hour=23, minute=59, second=59, microsecond=999999)
            else:
                end_dt = start_dt + timedelta(minutes=duration)
            if start_dt <= now < end_dt:
                return start_dt

        yesterday = now.date() - timedelta(days=1)
        if yesterday.weekday() in weekdays and duration is not None:
            start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(days=1)
            end_dt = start_dt + timedelta(minutes=duration)
            if start_dt <= now < end_dt:
                return start_dt
        return None

    def _get_winning_active_item(
        self, items: list[dict[str, Any]], now: datetime
    ) -> dict[str, Any] | None:
        """Among items active at now, return the one with the latest start time (that slot overrides others)."""
        active = [item for item in items if self._is_item_active(item, now)]
        if not active:
            return None
        best_item = None
        best_start: datetime | None = None
        for item in active:
            start_dt = self._get_item_start_dt(item, now)
            if start_dt is not None and (best_start is None or start_dt > best_start):
                best_start = start_dt
                best_item = item
        return best_item

    def _winning_item_wants_on(self, entity_id: str, winning_item: dict[str, Any] | None) -> bool:
        """True if the winning (highest-priority) slot means the device should be on.
        For climate: off when slot has hvac_mode 'off', else on when it has a mode."""
        if not winning_item:
            return False
        domain = entity_id.split(".")[0] if "." in entity_id else ""
        if domain != "climate":
            return True
        ss = winning_item.get(ITEM_SERVICE_START)
        if not ss or not isinstance(ss.get("value"), dict):
            return False
        mode = ss["value"].get("hvac_mode")
        if mode is None:
            return False
        return str(mode).strip().lower() != "off"

    def _is_item_active(self, item: dict[str, Any], now: datetime) -> bool:
        """Check if a schedule item is enabled and currently in its time window."""
        if not item.get(ITEM_ENABLED, True):
            return False

        time_str = item.get(ITEM_TIME)
        duration = _item_duration_minutes(item)
        weekdays = item.get(ITEM_WEEKDAYS, [])

        if not time_str or not weekdays:
            return False

        # Parse time
        match = TIME_PATTERN.match(time_str)
        if not match:
            return False

        hour = int(match.group(1))
        minute = int(match.group(2))

        # Check today
        if now.weekday() in weekdays:
            start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if duration is None:
                # No duration: active from start until end of day
                end_dt = now.replace(hour=23, minute=59, second=59, microsecond=999999)
            else:
                end_dt = start_dt + timedelta(minutes=duration)

            if start_dt <= now < end_dt:
                return True

        # Check if started yesterday and extends to today (cross-midnight)
        yesterday = now.date() - timedelta(days=1)
        yesterday_weekday = yesterday.weekday()

        if yesterday_weekday in weekdays and duration is not None:
            start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(days=1)
            end_dt = start_dt + timedelta(minutes=duration)

            if start_dt <= now < end_dt:
                return True

        return False

    def _calculate_next_transition(
        self, now: datetime, active_items: list[dict[str, Any]]
    ) -> datetime | None:
        """Calculate the next transition time (start or end) across all entities."""
        candidates = []
        
        # Add all possible start times
        for item in self.items:
            if not item.get(ITEM_ENABLED, True):
                continue
            
            next_start = self._calculate_next_start(item, now)
            if next_start:
                candidates.append(next_start)
        
        # Add end times for currently active items
        for item in active_items:
            next_end = self._calculate_item_end(item, now)
            if next_end:
                candidates.append(next_end)
        
        # Return earliest
        if candidates:
            return min(candidates)
        
        return None
    
    def _get_run_start(self, entity_id: str) -> datetime | None:
        """Return when the current run began, or None if the entity is off.

        An entity that became unreachable while on is still considered running.
        """
        state = self.hass.states.get(entity_id)
        if _entity_state_is_on(entity_id, state):
            return self._run_started.setdefault(entity_id, dt_util.as_utc(state.last_changed))
        if not _entity_is_unreachable(state):
            self._run_started.pop(entity_id, None)
        return self._run_started.get(entity_id)

    def _get_max_runtime_deadline(self, entity_id: str) -> datetime | None:
        """Return when the current run reaches the entity's max runtime, or None."""
        max_minutes = self._get_entity_max_runtime().get(entity_id, 0)
        run_start = self._get_run_start(entity_id)
        if max_minutes <= 0 or run_start is None:
            return None
        return run_start + timedelta(minutes=max_minutes)

    def _is_max_runtime_reached(self, entity_id: str) -> bool:
        """Return True if the current run has used up the entity's max runtime."""
        deadline = self._get_max_runtime_deadline(entity_id)
        return deadline is not None and deadline <= dt_util.utcnow()

    def _calculate_next_transition_for_entity(
        self, items: list[dict[str, Any]], now: datetime, active_items: list[dict[str, Any]]
    ) -> datetime | None:
        """Calculate the next transition time (start or end) for a specific entity.
        
        Candidates: end of active slots, max runtime of the current run, next slot starts.
        """
        candidates = []

        # Get entity_id from items
        entity_id = items[0].get(ITEM_ENTITY_ID) if items else None

        for item in active_items:
            item_end = self._calculate_item_end(item, now)
            if item_end:
                candidates.append(item_end)

        # A limit already reached is not a transition: the turn-off is under way
        deadline = self._get_max_runtime_deadline(entity_id) if entity_id else None
        if deadline and deadline > now:
            candidates.append(deadline)

        # Add all possible start times for this entity
        for item in items:
            if not item.get(ITEM_ENABLED, True):
                continue
            
            next_start = self._calculate_next_start(item, now)
            if next_start:
                candidates.append(next_start)
        
        # Return earliest
        if candidates:
            return min(candidates)
        
        return None

    def _calculate_next_start(
        self, item: dict[str, Any], now: datetime
    ) -> datetime | None:
        """Calculate next start time for an item."""
        time_str = item.get(ITEM_TIME)
        weekdays = item.get(ITEM_WEEKDAYS, [])
        
        if not time_str or not weekdays:
            return None
        
        # Parse time
        match = TIME_PATTERN.match(time_str)
        if not match:
            return None
        
        hour = int(match.group(1))
        minute = int(match.group(2))
        
        # Try next 8 days (today + 7 more days)
        for day_offset in range(8):
            candidate_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=day_offset)
            
            # Skip if in the past (including if it's exactly now, we want future)
            if candidate_dt <= now:
                continue
            
            # Check if weekday matches
            if candidate_dt.weekday() in weekdays:
                return candidate_dt
        
        return None

    def _calculate_item_end(
        self, item: dict[str, Any], now: datetime
    ) -> datetime | None:
        """Calculate end time for currently active item. Returns None if no duration (runs indefinitely)."""
        time_str = item.get(ITEM_TIME)
        duration = _item_duration_minutes(item)
        weekdays = item.get(ITEM_WEEKDAYS, [])

        if not time_str or not weekdays:
            return None

        if duration is None:
            return None  # No duration → no scheduled end

        # Parse time
        match = TIME_PATTERN.match(time_str)
        if not match:
            return None

        hour = int(match.group(1))
        minute = int(match.group(2))

        # Check today
        if now.weekday() in weekdays:
            start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            end_dt = start_dt + timedelta(minutes=duration)

            if start_dt <= now < end_dt:
                return end_dt

        # Check yesterday (cross-midnight)
        yesterday = now.date() - timedelta(days=1)
        yesterday_weekday = yesterday.weekday()

        if yesterday_weekday in weekdays:
            start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(days=1)
            end_dt = start_dt + timedelta(minutes=duration)

            if start_dt <= now < end_dt:
                return end_dt
        
        return None

    def _is_just_after_slot_end(
        self,
        items: list[dict[str, Any]],
        now: datetime,
        window_seconds: int | None = None,
        turned_on_at: datetime | None = None,
    ) -> bool:
        """Return True if now is within window_seconds after any slot's end (for recovery when timer was lost).

        A slot that ended before turned_on_at does not count: that run was started by someone else.
        """
        if window_seconds is None:
            window_seconds = RECOVERY_AFTER_SLOT_END_SECONDS

        def _is_recent(end_dt: datetime) -> bool:
            if turned_on_at and end_dt <= turned_on_at:
                return False
            return end_dt < now and (now - end_dt).total_seconds() <= window_seconds

        for item in items:
            if not item.get(ITEM_ENABLED, True):
                continue
            time_str = item.get(ITEM_TIME)
            duration = _item_duration_minutes(item)
            weekdays = item.get(ITEM_WEEKDAYS, [])
            if not time_str or not weekdays or duration is None:
                continue  # No-duration slots never "end", so skip them
            match = TIME_PATTERN.match(time_str)
            if not match:
                continue
            hour = int(match.group(1))
            minute = int(match.group(2))
            # Today
            if now.weekday() in weekdays:
                start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                end_dt = start_dt + timedelta(minutes=duration)
                if _is_recent(end_dt):
                    return True
            # Yesterday (slot ended in the night)
            yesterday = now.date() - timedelta(days=1)
            if yesterday.weekday() in weekdays:
                start_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(days=1)
                end_dt = start_dt + timedelta(minutes=duration)
                if _is_recent(end_dt):
                    return True
        return False

    def get_active_items_count(self, entity_id: str | None = None) -> int:
        """Get count of currently active items.
        
        Args:
            entity_id: If provided, only count items for this entity.
        """
        now = dt_util.now()
        if entity_id:
            # Get items for this entity
            items = [item for item in self.items if item.get(ITEM_ENTITY_ID) == entity_id]
            return len(self._get_active_items_for_entity(items, now))
        return len(self._get_active_items(now))

    def _sync_max_runtime_monitors(self) -> None:
        """Bring all max runtime timers in line with current limits and states."""
        for entity_id in (
            set(self._get_entity_max_runtime()) | set(self._max_runtime_deadlines) | set(self._max_runtime_turn_off_times)
        ):
            self._sync_max_runtime_monitor(entity_id)

    def _sync_max_runtime_monitor(self, entity_id: str) -> None:
        """Start, move or stop the max runtime timer of one entity.

        Runs whenever the entity is on, whoever turned it on and whether or not a slot is active.
        """
        deadline = self._get_max_runtime_deadline(entity_id)
        if deadline is None:
            self._stop_max_runtime_monitor(entity_id)
        elif deadline != self._max_runtime_deadlines.get(entity_id):
            self._stop_max_runtime_monitor(entity_id)
            self._max_runtime_deadlines[entity_id] = deadline

            async def _limit_reached(_now: datetime) -> None:
                self._max_runtime_timers.pop(entity_id, None)
                _LOGGER.warning("Max runtime reached for %s - auto shutting off", entity_id)
                await self._async_request_off(entity_id)

            delay = (deadline - dt_util.utcnow()).total_seconds()
            if delay > 0:
                self._max_runtime_timers[entity_id] = async_call_later(self.hass, delay, _limit_reached)
            else:
                self.hass.async_create_task(_limit_reached(dt_util.utcnow()))
        self._refresh_turn_off_time(entity_id)

    def _stop_max_runtime_monitor(self, entity_id: str) -> None:
        """Stop monitoring max runtime for entity."""
        cancel = self._max_runtime_timers.pop(entity_id, None)
        if cancel:
            cancel()
        self._max_runtime_deadlines.pop(entity_id, None)
        self._refresh_turn_off_time(entity_id)

    def _refresh_turn_off_time(self, entity_id: str) -> None:
        """Recalculate the turn-off time shown by the cards: when the current run is due to end."""
        turn_off_ms = None
        if self._get_run_start(entity_id) is not None:
            # A button and a slot do not cut each other short; the limit cuts both
            ends = [end for end in (self._get_button_end(entity_id), self._get_slot_end(entity_id)) if end]
            deadline = self._get_max_runtime_deadline(entity_id)
            end = min(filter(None, (max(ends, default=None), deadline)), default=None)
            if end:
                turn_off_ms = int(end.timestamp() * 1000)
        if turn_off_ms == self._max_runtime_turn_off_times.get(entity_id):
            return
        if turn_off_ms is None:
            del self._max_runtime_turn_off_times[entity_id]
        else:
            self._max_runtime_turn_off_times[entity_id] = turn_off_ms
        self.notify_listeners_immediate()

    @callback
    def button_pressed(self, entity_id: str) -> None:
        """Note a press: it starts a new run, so an unconfirmed turn-off of the previous one is dropped."""
        self._button_pressed_at[entity_id] = dt_util.utcnow()
        if not self._is_max_runtime_reached(entity_id):
            self._cancel_pending_off(entity_id)

    @callback
    def release_active_button(self, entity_id: str) -> None:
        """Forget the button of an entity that is off.

        While the entity runs, the button stays until its time is up: cards ask to clear it as soon as
        the browser's clock says so, and that clock may be wrong. Right after a press the entity may
        still report the end of its previous run, so then it is checked again a little later.
        """
        if self._get_run_start(entity_id) is not None:
            return
        cancel = self._button_check_cancels.pop(entity_id, None)
        if cancel:
            cancel()
        pressed_at = self._button_pressed_at.get(entity_id)
        if pressed_at:
            settle = BUTTON_SETTLE_SECONDS - (dt_util.utcnow() - pressed_at).total_seconds()
            if settle > 0:

                @callback
                def _check_again(_now: datetime) -> None:
                    self._button_check_cancels.pop(entity_id, None)
                    self.release_active_button(entity_id)

                self._button_check_cancels[entity_id] = async_call_later(self.hass, settle, _check_again)
                return
        self._cancel_button_turn_off(entity_id)
        self._remove_active_button(entity_id)

    def _get_button_end(self, entity_id: str) -> datetime | None:
        """Return when the active "Run for" button ends, or None if there is none or it is over."""
        button = (self.entry.options.get(STORAGE_ACTIVE_BUTTONS) or {}).get(entity_id)
        if not isinstance(button, dict):
            return None
        try:
            end = dt_util.utc_from_timestamp(int(button.get("timer_end") or 0) / 1000)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        return end if end > dt_util.utcnow() else None

    def _get_slot_end(self, entity_id: str) -> datetime | None:
        """Return the end of the slot that keeps the entity on right now, or None.

        A slot without duration only starts the device; it does not hold it on.
        """
        if not self.is_enabled:
            return None
        now = dt_util.now()
        items = [item for item in self.items if item.get(ITEM_ENTITY_ID) == entity_id]
        winning_item = self._get_winning_active_item(items, now)
        if not self._winning_item_wants_on(entity_id, winning_item):
            return None
        return self._calculate_item_end(winning_item, now)

    def _remove_active_button(self, entity_id: str) -> None:
        """Forget the button run of an entity."""
        active_buttons = dict(self.entry.options.get(STORAGE_ACTIVE_BUTTONS, {}))
        if active_buttons.pop(entity_id, None) is None:
            return
        new_options = {**self.entry.options, STORAGE_ACTIVE_BUTTONS: active_buttons}
        self.hass.config_entries.async_update_entry(self.entry, options=new_options)
        self.notify_listeners_immediate()

    def _cancel_button_turn_off(self, entity_id: str) -> None:
        """Cancel server-side button turn-off timer for entity."""
        if entity_id in self._button_turn_off_cancels:
            self._button_turn_off_cancels[entity_id]()
            del self._button_turn_off_cancels[entity_id]

    def _schedule_button_turn_off(self, entity_id: str, timer_end_ms: int) -> None:
        """Schedule server-side turn_off at timer_end (Unix ms). Survives app close."""
        import time as _time
        self._cancel_button_turn_off(entity_id)
        now_ms = int(_time.time() * 1000)
        delay_sec = max(0.0, (timer_end_ms - now_ms) / 1000.0)
        if delay_sec <= 0:
            return

        async def _fire(_dt: datetime) -> None:
            self._button_turn_off_cancels.pop(entity_id, None)
            await self._async_end_button(entity_id)

        self._button_turn_off_cancels[entity_id] = async_call_later(
            self.hass,
            delay_sec,
            _fire,
        )

    async def _async_end_button(self, entity_id: str) -> None:
        """The time of a button is up: turn the entity off, unless a slot keeps it on."""
        slot_goes_on = self._get_slot_end(entity_id) is not None
        self._remove_active_button(entity_id)
        if slot_goes_on:
            self._refresh_turn_off_time(entity_id)
        else:
            await self._async_request_off(entity_id)

    def _restore_button_turn_off_timers(self) -> None:
        """Cancel all button timers and re-schedule from active_buttons (startup/reload).

        A button whose time is up is ended now: it ran out while the integration was not running,
        or just before a reload that came ahead of its timer.
        """
        import time as _time
        for eid in list(self._button_turn_off_cancels.keys()):
            self._cancel_button_turn_off(eid)
        now_ms = int(_time.time() * 1000)
        active_buttons = self.entry.options.get(STORAGE_ACTIVE_BUTTONS, {}) or {}
        for eid, data in list(active_buttons.items()):
            if not eid or not isinstance(data, dict):
                continue
            timer_end = data.get("timer_end")
            if timer_end is None:
                continue
            try:
                te_ms = int(timer_end)
            except (TypeError, ValueError):
                continue
            if te_ms > now_ms:
                self._schedule_button_turn_off(eid, te_ms)
                self._refresh_turn_off_time(eid)
            else:
                self.hass.async_create_task(self._async_end_button(eid))
