# Changelog

## [1.2.0]

### Fixed

- **Disabled slots no longer keep the device on:** a disabled slot was still treated as active during its time window. A slot ending inside that window did not turn the device off (it ran until max run time), and a manual turn-off was immediately reverted.
- **Max run time always applies:** also while the scheduler is disabled, after a running slot is deleted or disabled, and when the limit is added or changed during a run. A lost connection no longer restarts the countdown; it counts from the moment the device was turned on, also across climate mode changes.
- **Turn-off is confirmed:** if the device does not report off, the command is repeated after 10 s, then with growing pauses up to 5 min. Previously a lost command left the device on, and reaching max run time inside a slot sent commands in a tight loop.
- **Lost connection:** a slot, button or max run time that ends while the device is unavailable is applied when it is back.
- **"Run for" button:**
  - The timer survives a lost connection and an HA restart. A timer that expired while HA was down now does turn the device off (unless an active slot keeps it on).
  - The end is calculated on the server from the duration, so a wrong clock on the phone or tablet no longer shifts or cancels it. `clear_active_button` has no effect while the device is on.
  - A press within 10 minutes after a slot is no longer switched off at once. The same goes for turning the device on by hand.
  - A device that reports its state late no longer loses the button.
  - A slot and a button no longer cut each other short: the device runs until the later end. Max run time still applies.
- **Simultaneous changes:** a slot start, slot end or button end is no longer lost when settings are saved or a card is used in that same moment.
- **Slots without duration:** a device turned off by hand, by a button or by max run time is no longer switched on again right away. It stays off until the next slot.
- **Turning off by hand in the first minute of a slot** is kept until the end of the slot. Previously the device was switched on again at once.
- **Devices that show up late:** a slot now runs when the device comes back as off after its start or after an HA restart; previously the whole slot was skipped. A device that is still on when it appears after a restart, outside its slots, is switched off.
- **Lost turn-on:** after a slot whose turn-on never arrived, switching the device on by hand is no longer undone at once.
- **Clock change:** a slot on the morning the clock changes is no longer missed.
- **`set_active_button`** reports an error when the end of the run cannot be registered.
- **Cards** are updated when only the turn-off time or the last run changes.
- **Climate slots:** switching off the duration of a slot, or changing its mode to Off, is saved. Previously the integration refused what the card sent.
- **Slots made in the card for `input_boolean`, `light` or `fan`** now switch the device. The card stored `switch.turn_on`/`turn_off` for them, which has no effect on other devices; already stored slots work too.

### Security

- Changing slots, max run time, buttons or the enabled state now requires permission to control the affected entities. Previously a read-only user could switch devices and run admin-only services through a slot.
- A slot can only call services of its own entity's domain (or `homeassistant.turn_on`/`turn_off`; `switch.turn_on`/`turn_off` is treated the same), and always targets its own entity. Slots with other services are rejected; already stored ones no longer run them.

### Compatibility

- Tested with Homie Scheduler Cards 1.2.0 and Home Assistant 2026.12.

## [1.1.0]

### Fault tolerance

- **State change reschedule:** On every `state_changed` for a tracked entity, the integration runs a full reschedule and enforce cycle for that entity. This ensures `max_runtime_turn_off_times` and per-entity timers are updated immediately (e.g. when an entity goes from `unknown` to `on` after a reconnect, the card shows "will be off in …" and max run time is enforced).
- **Unknown → off:** When a device reports `off` after being `unknown` or `unavailable`, the integration sends an explicit `turn_off` once so the relay is confirmed off.
- **Expired button timers after downtime:** When the integration restarts, button turn-off timers from "RUN FOR" are restored. If a timer already expired while HA was down, turn-off is scheduled with zero delay so the device is switched off as soon as the integration is back.
- **Button duration in display:** When the max-runtime monitor starts for an entity that was turned on via a button (e.g. "Run for 20 min"), the integration uses the earlier of button end time and max run time for `max_runtime_turn_off_times`, so the card shows the button duration (e.g. "Will be off in 20 min") instead of switching to max run time (e.g. 1 h).

### Compatibility

- Tested with Homie Scheduler Cards 1.1.2.

## [1.0.9]

### Changed

- **Cold start (HA restart):** On first run after restart, the scheduler enforces schedule state once per entity (turn on or turn off according to the current winning slot) so that relays/devices recover correctly if HA was down. Slots that have no duration (e.g. climate "run until next slot" or indefinite) are no longer turned on at startup; the integration waits for the next slot transition so we don't start an indefinite run at boot.
- **Max run time settings:** You can now add multiple entities with per-entity limits. The list of supported entities is expanded (you can set max run time for climate and other supported domains as well).

### Compatibility

- Tested and compatible with Homie Scheduler Cards 1.1.0 (no API or service changes required).

## [1.0.8]

### Changed

- Entity state: `unavailable` and `unknown` are treated as off; supported domains (switch, climate, water_heater) with "off means off" (climate, water_heater) for correct on/off detection.
- When an entity is removed from the schedule (slot deleted), integration calls `turn_off` for that entity if the domain supports it.
- Recovery after slot end: `RECOVERY_AFTER_SLOT_END_SECONDS` (10 min) — if HA was down when a slot ended, we still turn off the entity if "now" is within this window after slot end.
- Max runtime after HA restart: use `state.last_changed` to compute remaining time; if remaining ≤ 0, turn off immediately.
- Latest activity (last run): updated from `state_changed` when entity turns off (started_at/ended_at from old_state/new_state.last_changed); history-based refresh only on HA load.

### Fixed

- In `_async_enforce_switch_state` (should be off, is on): use fresh `now = dt_util.now()` before comparisons to avoid using stale time.

## [1.0.7]

### Changed

- Max run time: single place — all turn-off times (slots, button, external) are capped by `_effective_turn_off_time()`;
- Small Fix: latest activity time 

## [1.0.6]

### Fixed

- "Runs will be off" countdown no longer resets when toggling schedule on/off; reload no longer stops or restarts max_runtime monitors

## [1.0.5]

### Changed

- Latest activity: single source of truth — `entity_last_run` in Store only; removed option `entities_for_last_run` from config entry
- On startup we subscribe to entities from Store keys (`entity_last_run`); status card adds new entities via service `register_entity_for_last_run`
- On HA restart: schedule and slot timers rebuilt from config; latest activity and active "run for" timers restored from Store/options

## [1.0.4]

### Changed

- Button turn-off timers run on the server (survive app close; restore after HA restart)
- Service `register_entity_for_last_run`: status card registers entity so Latest activity is recorded for external turn-on
- Latest activity: store and show duration with seconds (e.g. "4 min 30 s")
- Call `async_migrate_entry` in setup so entity renames (v2→v3) run

## [1.0.3]

### Changed

- Track state for entities in `active_buttons` (e.g. recirculation-only) so "Latest activity" is recorded
- When adding a state listener for an entity that is already ON, set `last_run_start` so last run is saved when it turns off

## [1.0.2]

### Changed

- Reduced log verbosity: removed routine DEBUG/INFO from reschedule loop, slot calculations, and transition scheduling

## [1.0.1]

### Changed
- Simplified entity structure: `sensor.homie_schedule_next_run` and `sensor.homie_schedule_status` removed
- Improved max runtime setting for entities
- Overlap and cold start: one formula — `turn_off = min(slot_end, entity_start + max_runtime)`
- On overlap, `active_buttons.timer_end` and `duration` are updated so the status card shows the corrected "will be off" time
- Settings: removed `step=5` restriction on "Time to turn off" — any integer value (step=1) is now allowed
