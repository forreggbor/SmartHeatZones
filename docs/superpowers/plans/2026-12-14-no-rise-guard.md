# No-rise Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A zone that heats without its controlling temperature rising falls back to limp mode and tells the user (#34).

**Architecture:** A small pure class (`RiseGuard`) tracks one window per zone, fed by the one-minute watchdog. A trip is one more branch of the sensor chain. Settings join the existing limp form pieces.

**Tech Stack:** Home Assistant custom integration (Python), pytest with pytest-homeassistant-custom-component.

**Spec:** `docs/superpowers/specs/2026-12-14-no-rise-guard-design.md`

## Decisions

| #  | Chosen, over the alternative                                              | Rung | Why                                                    |
|----|---------------------------------------------------------------------------|------|--------------------------------------------------------|
| D1 | Pure `rise_guard.py`, not inline in `climate.py`                          | 3    | `decision.py` is the same kind of pure helper          |
| D2 | A trip is a `sensor_fault` value, not a separate state                    | 5    | limp mode already keys on fault plus source `none`     |
| D3 | `observe` from the watchdog only, not also on sensor events               | 5    | the watchdog runs every minute                         |
| D4 | A tripped primary that goes silent stays in limp, does not use the backup | 1    | the backup may be blind; decided by Gábor              |
| D5 | The trip is dropped when leaving OFF, not when entering it                | 1    | a drop on OFF lets auto heat restart switch HEAT on    |
| D6 | Settings in the `limp.py` form pieces, not in both flows                  | 3    | both flows use those helpers                           |
| D7 | The guard watches wanted heating, not relay health                        | 5    | relay faults have their own notice                     |

D4 has a consequence: with the defaults the radiator window (90 min) is shorter than the silence
limit (2 h), so a radiator zone whose primary dies while heating never reaches its backup, and after
the sensor is repaired the zone stays in limp mode until the reading differs by 0.2 °C or the zone is
switched off and on.

## Checked against the incident

The backup (ground floor) read 22.5 at 00:12, 22.3 at 01:09, 22.1 at 02:42 and 22.3 again only at 06:38,
after the boiler had stopped. It never rose during the run, so a 90 min window trips at about 01:43.

## Global Constraints

- Rise step 0.2 °C (inclusive, tolerate float error: 21.0 → 21.2 counts).
- Window: radiator 90 min, underfloor 150 min; 0 switches the guard off; allowed 0–720.
- Fault code `no_temperature_rise`; fail-safe event `state` value `no_rise`.
- Every trip, release and ignored setting is written to the log with the zone name.
- Code, comments and docs in English; notification and form texts in `strings.json`, `translations/en.json`, `translations/hu.json`.
- The working tree holds the uncommitted #33 change (also in `tests/test_limp_settings.py`): never revert a whole file.
- Do not commit, push, change the version or the CHANGELOG.
- Run only the tests affected by the change. Do not run new tests against the old code after the fix.
- A subagent's reported finding is unverified input.
- Tests run in Docker:
  `timeout 900 docker run --rm -v "$PWD":/src:ro -v shz-pip-cache:/root/.cache/pip python:3.14-slim sh -c "cp -r /src /w && cd /w && pip install -q -r requirements_test.txt >/dev/null 2>&1 && python -m pytest -q -p no:cacheprovider <test files> 2>&1 | tail -15"`

## Review Focus

- A primary that tripped the guard and then goes silent: the zone must stay in limp mode, not move to a backup that may be blind (Task 3 test).
- A primary that is briefly unreadable after a backup trip must not release the trip (Task 1 test).
- A door opened and closed during heating starts a new window (Task 1 test).
- A zone switched off after a trip stays off (Task 3 test).
- A backup wobbling by one step (22.3 ↔ 22.5) never trips (spec's "lowest value" rule, accepted).
- A restart or reload forgets a trip (accepted in the spec).

---

### Task 1: The guard itself

**Files:**
- Create: `custom_components/smartheatzones/rise_guard.py`
- Modify: `custom_components/smartheatzones/const.py`
- Test: `tests/test_rise_guard.py`

**Interfaces:**
- Produces, in `const.py`: `CONF_RISE_WINDOW = "no_rise_min"`, `CONF_RISE_WINDOW_RADIATOR = "no_rise_radiator_min"`, `CONF_RISE_WINDOW_UNDERFLOOR = "no_rise_underfloor_min"`, `DEFAULT_RISE_WINDOW_RADIATOR = 90`, `DEFAULT_RISE_WINDOW_UNDERFLOOR = 150`, `MAX_RISE_WINDOW = 720`, `RISE_STEP = 0.2`, `FAULT_NO_RISE = "no_temperature_rise"`.
- Produces, in `rise_guard.py`:
  - `resolve_rise_window(common: dict, zone: dict, heating_mode: str, zone_name: str) -> Optional[timedelta]`: zone value, else the common value of the heating mode, else the default; `None` when the value is 0; a value that is not a number in 0–720 is logged as a warning and skipped.
  - `class RiseGuard(window: Optional[timedelta])` with `tripped: Optional[tuple[str, float]]` (source, value at the trip), `observe(heating: bool, source: str, value: Optional[float], now: datetime) -> bool` (True only at the moment it trips), `recovered(primary_value: Optional[float]) -> bool`, `restart() -> None` (drop the running window, keep a trip), `reset() -> None` (drop both).

- [ ] **Step 1: Write the failing tests** (window 90 min unless noted)
  - `test_trips_after_a_full_window_without_rise`: 21.0 at 0 min, False at 89, True at 90; `tripped == ("primary", 21.0)`; a further call returns False.
  - `test_each_rise_starts_a_new_window`: 21.0 at 0, 21.2 at 60; False at 149, True at 150.
  - `test_rise_is_measured_from_the_lowest_value`: 21.0 at 0, 20.6 at 30, 20.8 at 60; False at 149, True at 150.
  - `test_heating_off_or_source_change_restarts_the_window`: after `heating=False` at 60 and heating again at 61, False at 150, True at 151; the same for a switch from "primary" to "backup".
  - `test_restart_keeps_a_trip_and_reset_drops_it`.
  - `test_without_a_window_or_reading_nothing_trips`: `window=None`, value `None`, source `"none"`.
  - `test_recovery`: backup trip: `recovered(None)` False, `recovered(18.0)` True. Primary trip at 21.0: False for `None`, 21.0, 21.1; True for 21.2 and 20.8.
  - `test_resolve_rise_window`: radiator default 90 min, underfloor 150; common value 120 wins over the default; zone value 45.0 wins over common; zone 0 and common 0 give None; zone `"x"` falls back to the common value and logs a warning.
- [ ] **Step 2: Run `tests/test_rise_guard.py`**, expect an import failure.
- [ ] **Step 3: Implement the constants and `rise_guard.py`** (file header like the other modules; no Home Assistant imports).
- [ ] **Step 4: Run the same file**, expect all to pass.

### Task 2: Settings and form texts

**Files:**
- Modify: `custom_components/smartheatzones/limp.py` (`common_limp_schema`, `zone_limp_schema`, `COMMON_OPTIONAL_KEYS`, `ZONE_OPTIONAL_KEYS`)
- Modify: `custom_components/smartheatzones/strings.json`, `translations/en.json`, `translations/hu.json`
- Test: `tests/test_limp_settings.py`

**Interfaces:**
- Consumes: the `CONF_RISE_WINDOW*`, default and maximum constants of Task 1.
- Produces: the three keys stored in the common and zone entries.

- [ ] **Step 1: Write the failing test** `test_rise_windows_are_saved_and_cleared_by_the_options_flows`: the common options form accepts 120 and 0 for the two common keys and stores them; the zone options form stores `no_rise_min = 45`, and submitting without the field removes it.
- [ ] **Step 2: Run it**, expect a failure.
- [ ] **Step 3: Add the fields**: number box in minutes, 0–720, pre-filled with `suggested_value` (the common fields with their defaults, the zone field empty unless set); add the keys to the two optional-key tuples.
- [ ] **Step 4: Add `data` and `data_description` texts** to every `config` and `options` step that renders these schemas, in the three files. Text for the zone field: empty inherits the common value, 0 switches the check off for the zone.
- [ ] **Step 5: Run `tests/test_limp_settings.py`**, expect all to pass.

### Task 3: Wiring into the zone

**Files:**
- Modify: `custom_components/smartheatzones/climate.py` (`async_setup_entry`, `__init__`, `_sensor_changed`, `_run_sensor_chain`, `_watchdog`, `_set_heating`, `async_set_hvac_mode`, `async_set_preset_mode`, `async_set_temperature`, `_announce_sensor_state`)
- Modify: `strings.json`, `translations/en.json`, `translations/hu.json` (`exceptions.failsafe_no_rise`)
- Test: `tests/test_rise_guard.py`

**Interfaces:**
- Consumes: `resolve_rise_window`, `RiseGuard`, `FAULT_NO_RISE`.
- Produces: constructor parameter `rise_window: Optional[timedelta]`; `sensor_fault == "no_temperature_rise"`; event state `no_rise`.

- [ ] **Step 1: Write the failing tests** (window 60, limp 0/60 so that limp means "off"; report sensors with `force_update=True` to keep them from going silent; step the clock only with `run_minutes` from `tests/test_limp.py`, because one `advance()` is a single watchdog tick)
  - `test_blind_backup_trips_the_guard_and_the_primary_releases_it`: silence limit 0.5 h, backup `sensor.other` reporting 19.0 every 10 min, primary silent. After the switch to the backup plus 61 min: `sensor_fault == "no_temperature_rise"`, `sensor_source == "none"`, relay turned off, one `no_rise` event, the notification message contains the backup entity id and `60`, in English and, with the Home Assistant language set to `hu`, in Hungarian (pattern: `tests/test_notifications.py`). Primary reports again: fault `None`, relay on again.
  - `test_primary_trip_is_released_only_by_a_changed_value`: silence limit 24 h; 61 min flat at 19.0 trips; 19.1 stays tripped; 19.2 releases.
  - `test_tripped_primary_that_goes_silent_stays_in_limp_mode`: silence limit 2 h, backup configured and reporting; trip at 61 min; the primary's last report is at minute 0; at 130 min still `no_temperature_rise` and source `"none"`, and the log has one line saying the tripped primary is now `sensor_stale`.
  - `test_switched_off_stays_off_and_switching_on_releases_the_trip`: after a trip, HVAC off; 3 minutes later the mode is still off and no relay-on was sent. Then heat; within two watchdog ticks fault `None` and relay on.
  - `test_rising_temperature_keeps_heating`: 19.2 at 50 min, 19.4 at 100 min; no fault at 150 min.
- [ ] **Step 2: Run them**, expect the trip tests to fail.
- [ ] **Step 3: Implement in `climate.py`:**
  - `_watchdog`: first, in its own `try/except` with `_LOGGER.exception` like its neighbours, call `observe(self._is_heating, self._sensor_source, self._current_temp, dt_util.utcnow())`; on True log an error with window, source and value. The sensor chain that follows applies the trip. This is the only place that calls `observe`.
  - `_run_sensor_chain`: after `_sensor_problem()`, when `tripped` is set: the primary value is the number of the primary state only when there is no problem and the state parses, else `None`. If `recovered(value)`: log, `reset()`, continue with the normal chain. Otherwise set `_sensor_fault = FAULT_NO_RISE`, `_sensor_source = SENSOR_SOURCE_NONE`, `_current_temp = None`, log once each change of the primary's problem, announce `"no_rise"` with that problem (else `FAULT_NO_RISE`) as cause, apply limp, write state, return.
  - `_sensor_changed`: when `tripped` is set, run the sensor chain and return before `_current_temp` is assigned.
  - `_set_heating`: when switching off, `restart()`.
  - `async_set_hvac_mode`, `async_set_preset_mode`, `async_set_temperature`: where the zone leaves OFF for HEAT, `reset()` and log it if a trip was dropped. Switching to OFF keeps the trip.
  - `_announce_sensor_state`: state `"no_rise"` uses message `failsafe_no_rise` with placeholders `zone`, `cause`, `minutes`, `sensor` (entity that tripped), `on`, `period`, `diagnosis`.
- [ ] **Step 4: Add `failsafe_no_rise` text** to the three files: the zone heated for `{minutes}` minutes without `{sensor}` rising (`{cause}`); it now runs in limp mode `{on}` of every `{period}` minutes; check the sensor, the zone relay and the boiler.
- [ ] **Step 5: Run** `tests/test_rise_guard.py tests/test_failsafe.py tests/test_backup_sensor.py tests/test_limp.py tests/test_limp_settings.py tests/test_afterheat.py tests/test_notifications.py tests/test_overview.py tests/test_boiler_counters.py tests/test_relay_unavailable.py tests/test_sensor_health.py tests/test_zone_snapshot.py`, expect all to pass.

### Task 4: Documentation

**Files:**
- Modify: `docs/configuration.md`, `docs/troubleshooting.md`, `docs/advanced-features.md`

- [ ] **Step 1: Describe the check** in `configuration.md`: what trips it, the three settings and defaults, how it is released, the limits from the spec, and that a sensor reporting in coarse steps needs a longer window or 0.
- [ ] **Step 2: Add the notification** to `troubleshooting.md`: what `no_temperature_rise` means; check the sensor, the relay and the boiler.
- [ ] **Step 3: Update `advanced-features.md`**: the fail-safe description, the `sensor_fault` values and the event `state` list.
- [ ] **Step 4: Check** with `grep -rn "sensor_fault\|sensor_stale\|recovered" docs/*.md README.md` that no list of fault codes or event states lacks the new values.
