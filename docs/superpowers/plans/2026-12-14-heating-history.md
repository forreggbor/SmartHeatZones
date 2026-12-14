# Own Heating History Implementation Plan (#35)

**Goal:** The integration keeps its own boiler/zone heating log with a configurable retention and serves it
to the frontend over a websocket command.

**Architecture:** A pure model (`history_log.py`) turns observations into per-UTC-day records and merges
them into the API answer. A recorder (`history_recorder.py`), owned by the common settings entry, feeds it
from Home Assistant, persists one `Store` file per day and registers the websocket command.

**Tech stack:** Python, Home Assistant `helpers.storage.Store`, `websocket_api`, pytest in Docker.

**Spec:** `docs/superpowers/specs/2026-12-14-heating-history-design.md` (approved)

## Global constraints
- Code and comments English; texts in `strings.json` (Hungarian, as the file is), `translations/hu.json`, `translations/en.json`.
- No commit, no version bump, no changelog. The working tree holds earlier uncommitted work: never revert a file.
- Tests run only in Docker: `sh /tmp/claude-1000/s/507420774955/scratchpad/t.sh <files>` (repo mounted read-only).
  Run only the affected tests. See a new test fail before its code exists; never test old code.
- Every failure is logged with the integration's logger; a history failure never stops heating control.
- Retention: option `history_days`, default 90, 7..365. API schema 1, epoch milliseconds, overview field `history_schema: 1`.

## Verified facts
- `Store` (HA in the test image): a corrupt JSON file is renamed to `.corrupt.<time>`, logged as error, and
  `async_load` returns None. A newer version or other read error raises. A write error is logged by `Store`
  and swallowed. `async_delay_save` postpones on every call, so it is not used.
- The common entry is never reloaded on an options change (`async_reload_zones` reloads zones only).
- `BoilerManager` learns the switch at the first zone setup; with no zone loaded only `overview._boiler_entity(hass, boiler)` gives it.
- A zone registers in `BoilerManager` before it has restored its state (`climate.py`, `async_added_to_hass`).

## Decisions (decision ladder)
| Decision | Why (rung) |
|----------|------------|
| Observations are coalesced 1 s after a trigger | A reloading or starting zone is read only when set up (1) |
| Silence over 10 min or a clock step back ends coverage instead of extending it | Never invent (1) |
| `continued` is derived when reading, not stored | Fewer moving parts (5) |
| Pruning removes by date, a bounded loop over 400 days before the cutoff | `Store` cannot list keys; testable with `hass_storage` (5) |
| A day whose file failed to load is never written | Old data is not overwritten (1) |
| A day change reads the stored day and merges it before the first write | Old data is not overwritten (1) |

## Review Focus
1. Restart or common-options save while heating: one start, not two.
2. Hard power cut: coverage and running period end at the last save.
3. A period across UTC midnight (01:00/02:00 local): one period, no `continued`.
4. Boiler switch unavailable: not covered, not "did not run".
5. A damaged or unreadable day file: logged, heating unaffected, other days served.

---

### Task 1: Pure model `history_log.py`

**Files:** create `custom_components/smartheatzones/history_log.py`, `tests/test_history_log.py`;
modify `const.py` (`CONF_HISTORY_DAYS="history_days"`, `DEFAULT_HISTORY_DAYS=90`, `MIN_HISTORY_DAYS=7`,
`MAX_HISTORY_DAYS=365`, `HISTORY_SCHEMA=1`, `DATA_HISTORY="history"`).

**Interfaces (produces):**
- `MAX_SILENCE_MS = 600_000`, `CONTINUED_GAP_MS = 600_000`
- `utc_day(ms: int) -> str` (`YYYY-MM-DD`), `day_start_ms(day: str) -> int`
- `ZoneReading(NamedTuple)`: `name: str, heating: bool, current: float|None, target: float|None`
- Day record: `{"boiler": Track, "zones": {key: {"name": str, **Track}}}`, `Track = {"cov": [[s,e]], "on": [[s,e]]}`;
  zone tracks also `"t": [[ms, current, target]]`.
- `class HistoryLog`: `day: str|None`, `data: dict`;
  `load(day: str, data: dict|None) -> None` (adopt stored data, nothing open);
  `merge(day: str, stored: dict) -> None` (add the stored intervals and samples of the current day, ordered by start);
  `observe(now: int, boiler: bool|None, zones: dict[str, ZoneReading]) -> list[tuple[str, dict]]`
  (returns finished days; None boiler / missing zone = not covered).
- `query(days: list[dict], zones: dict[str, str], start: int, end: int) -> dict` — `days` oldest first,
  `zones` maps key → (current entity_id, current name); returns `{"boiler": {"coverage","periods"}, "zones": [{"entity_id","name","coverage","periods","samples"}]}`
  sorted by name.

**Rules:**
- `observe` first extends what was open up to `now`, then applies the new state. More than `MAX_SILENCE_MS`
  since the last observation closes everything without extending. `now` before the last observation: close
  everything, record nothing.
- New UTC day: the old day is extended to midnight and returned; every open track starts the new day at
  midnight with its open period and its current sample.
- A sample is appended when (current, target) differs from the last one, and whenever a coverage interval opens.
- `query`: join intervals that touch (`next.start <= prev.end`); return intervals overlapping [start, end)
  with their real bounds. A period gets a third element `True` when the previous period ended exactly at the
  end of a coverage interval and this one starts later, within `CONTINUED_GAP_MS`. Samples: those in
  (start, end], preceded by the last one at or before `start` if one coverage interval holds both.
  Every key of `zones` is returned, with empty arrays when it has no data; keys found only in the data are not.

- [ ] Step 1: tests (times in ms from `T = day_start_ms("2026-12-14") + 3_600_000`, `M = 60_000`):
  - `test_periods_and_coverage`: off at T, on at T+M, off at T+5M → boiler coverage `[[T, T+5M]]`, periods `[[T+M, T+5M]]`.
  - `test_unknown_boiler_is_not_covered`: on, None at T+M, on at T+3M → two coverage intervals, second period `[.., .., True]`.
  - `test_long_silence_is_a_gap`: on at T, on at T+30M → coverage `[[T,T],[T+30M,T+30M]]`, no `True`.
  - `test_clock_step_back_records_nothing`.
  - `test_midnight_is_invisible`: on at 23:59 and 00:01 → `observe` returns the old day; `query` over both gives one period, one coverage, no `True`.
  - `test_reload_after_load_is_continued`: day A observed on, its `data` loaded into a new `HistoryLog`, on at +2M → second period `True`; off-then-on inside one coverage → no `True`.
  - `test_samples_on_change_and_in_force_at_start`: null current kept; query starting mid-interval returns the earlier sample first; not returned when `start` lies in a gap.
  - `test_query_returns_real_start_and_only_known_zones`.
- [ ] Step 2: run, expect collection error.
- [ ] Step 3: implement. Step 4: run, all pass.

### Task 2: Recorder, storage, websocket, overview field

**Files:** create `custom_components/smartheatzones/history_recorder.py`, `tests/test_history.py`; modify
`__init__.py` (common entry: start the recorder **before** `async_forward_entry_setups`, stop it on unload
after the platforms; a start failure is logged with `_LOGGER.exception` and setup continues),
`manifest.json` (`"dependencies": ["websocket_api"]`; version untouched), `overview.py` (`history_schema`
only when `DATA_HISTORY` is in `hass.data[DOMAIN]`), `sensor.py` (add `history_schema` to `_unrecorded_attributes`).

**Interfaces (produces):** `class HistoryRecorder(hass, boiler)`: `async_start()`, `async_stop()`,
`async_query(start_ms: int, end_ms: int) -> dict`, property `retention_days: int` (read live from
`_get_common_settings`, `int(...)`, default 90); `async_register_history_api(hass)`.

**Rules:**
- Start order: load today, register the websocket command, subscribe, set `hass.data[DOMAIN][DATA_HISTORY]`,
  schedule one observation. Stop removes all listeners (boiler, state, intervals, pending call, stop event),
  observes, saves and pops `DATA_HISTORY`; it runs **before** `DATA_COMMON_SETTINGS` is popped.
- A day is loaded (`load` at start, `merge` after a day change) before it is first written.
- Without loaded common settings nothing is pruned.
- `tests/test_overview.py` boiler listener counts become 2, 2, 0.
- Tests: mocked services move no state, so set `BOILER`/`RELAY` to `on` by hand; step the clock under 10 min.
- Store key `f"{DOMAIN}.history_{day}"`, version 1.
- Triggers: `boiler.add_listener`, `EVENT_STATE_CHANGED` filtered to the zones' and the boiler switch's
  entity ids, a 60 s interval. All go through one 1 s `async_call_later`; the interval, save, query and stop
  observe directly (stop cancels the pending call). `observe` catches and logs everything.
- Readings: boiler `on`/`off` → True/False, anything else None; zone key `zone.platform.config_entry.entry_id`,
  `heating = zone.hvac_action == "heating"`, `current = zone.native_current_temperature`, `target = zone.native_target_temperature`.
- Save today every 5 min (observe first) and on `EVENT_HOMEASSISTANT_STOP` and on stop; a finished day is
  kept in memory until its `async_save` returns, so a query never misses it.
- Start: load today. If `async_load` raises: `_LOGGER.exception`, record in memory, never save that day.
- Prune at start and when the day or the retention changes: `async_remove` the days `cutoff-400 .. cutoff-1`
  where `cutoff = today - retention`; errors logged.
- `async_query`: observe; clamp `start` to now − retention, `end` to now; load the days from one before
  `start`, further back while the earliest loaded day has a period beginning at its midnight; a day that
  fails to load is logged and skipped. Zones = registered zones. Adds `schema`, `retention_days`.
- Websocket `smartheatzones/history` `{start: str, end: str}`, no `require_admin`; both must parse with a
  time zone and `start < end`, else `invalid_format`; no recorder → `not_found`; an exception is logged
  and answered `unknown_error`.

- [ ] Step 1: tests (reuse `setup_zone`, `SENSOR`, `BOILER`, `CLIMATE` from `tests/test_failsafe.py`;
  `freezer`, `async_fire_time_changed`, `hass_ws_client`, `hass_read_only_access_token`, `hass_storage`):
  - `test_heating_is_served_to_a_non_admin_user`: heating zone, 10 min → result `schema 1`, `retention_days 90`,
    one boiler period, zone `entity_id == CLIMATE` with period and sample `[t, 19.0, 21.0]`.
  - `test_overview_announces_the_history`: `history_schema == 1`.
  - `test_invalid_range_is_refused`: naive time; `start >= end`.
  - `test_saved_every_five_minutes_and_on_stop` (`hass_storage` holds today's key).
  - `test_common_settings_save_is_not_a_second_start`: heating, `hass.config_entries.async_update_entry` of the
    common entry → after 2 min one boiler period and one zone period (or a `True` continuation).
  - `test_restart_is_continued`: unload and set up the common entry (and zone) again while heating.
  - `test_unreadable_day_is_not_overwritten`: `hass_storage` today's key with `"version": 2` → error logged,
    the zone still heats, the stored content is unchanged after 6 min.
  - `test_old_days_are_removed`: a stored day older than retention disappears at start.
- [ ] Step 2: run, expect failures. Step 3: implement. Step 4: run
  `tests/test_history.py tests/test_history_log.py tests/test_overview.py tests/test_failsafe.py tests/test_boiler_counters.py`.

### Task 3: Retention setting

**Files:** modify `config_flow.py` and `options_flow.py` (common settings schema: `vol.Optional(CONF_HISTORY_DAYS,
default=<stored or 90>)`, `NumberSelector(min=7, max=365, step=1, mode="box")`), `strings.json`,
`translations/hu.json`, `translations/en.json` (`data` + `data_description`, both flows); test in `tests/test_history.py`.

- [ ] Step 1: `test_retention_is_saved_and_applied`: common options flow with `history_days: 30` (include
  `boiler_main` and `outdoor_temp_sensor: "sensor.outdoor"`, see issue #36) → websocket answers `retention_days 30`
  and a 40 day old stored day is removed within 5 min. Also the config flow shows the field.
- [ ] Step 2: fails. Step 3: implement. Step 4: run `tests/test_history.py tests/test_limp_settings.py`.

### Task 4: Documentation

`docs/configuration.md` (setting), `docs/advanced-features.md` ("Heating history": what is recorded, files
in `.storage`, gaps, websocket request/answer as in the spec). No README or changelog change.
