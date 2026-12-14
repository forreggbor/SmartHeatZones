"""
SmartHeatZones - heating history recorder.

Feeds history_log with the state of the boiler switch and the zones, keeps one Store file per
UTC day, removes days older than the retention and answers the websocket history command.
A failure here is logged and never reaches the heating control.
"""

import logging
from datetime import timedelta
from typing import Optional

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED, STATE_OFF, STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, HassJob, HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .boiler_manager import BoilerManager
from .climate import _get_common_settings
from .const import (
    CONF_HISTORY_DAYS,
    DATA_COMMON_SETTINGS,
    DATA_HISTORY,
    DEFAULT_HISTORY_DAYS,
    DOMAIN,
    HISTORY_SCHEMA,
    LOG_PREFIX,
    MAX_HISTORY_DAYS,
    MIN_HISTORY_DAYS,
)
from .history_log import DAY_MS, HistoryLog, ZoneReading, day_start_ms, query, utc_day
from .overview import _boiler_entity

_LOGGER = logging.getLogger(__name__)

OBSERVE_INTERVAL = timedelta(seconds=60)
SAVE_INTERVAL = timedelta(minutes=5)
PRUNE_DEPTH_DAYS = 400  # how far behind the cutoff old day files are looked for
MAX_QUERY_DAYS = 32  # a month: a longer range would hold up the event loop that also controls the heating
STORE_VERSION = 1


def history_retention_schema(values: dict) -> dict:
    """The retention field of the common settings forms."""
    return {
        vol.Optional(
            CONF_HISTORY_DAYS, default=values.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(min=MIN_HISTORY_DAYS, max=MAX_HISTORY_DAYS, step=1, mode="box")
        ),
    }


def _now_ms() -> int:
    return int(dt_util.utcnow().timestamp() * 1000)


class HistoryRecorder:
    """Records and serves the heating history; owned by the common settings entry."""

    def __init__(self, hass: HomeAssistant, boiler: BoilerManager):
        self.hass = hass
        self._boiler = boiler
        self._log = HistoryLog()
        self._writable: set[str] = set()  # days whose stored file was read, so writing keeps what was there
        self._finished: dict[str, dict] = {}  # past days not yet on disk
        self._unsubs: list[CALLBACK_TYPE] = []
        self._pending: Optional[CALLBACK_TYPE] = None
        self._unsub_stop: Optional[CALLBACK_TYPE] = None
        self._pruned: Optional[tuple[str, int]] = None  # (day, retention) of the last pruning
        self._last_seen = 0  # time of the last observation, to report a clock step back

    @property
    def retention_days(self) -> int:
        """Retention from the common settings, read live."""
        return int(_get_common_settings(self.hass).get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))

    # --------------------------------------------------------------------------
    # Lifecycle
    # --------------------------------------------------------------------------

    async def async_start(self) -> None:
        """Load today, then follow the boiler, the zones and the clock."""
        day = utc_day(_now_ms())
        data, readable = await self._async_load(day)
        self._log.load(day, data)
        if readable:
            self._writable.add(day)
        self._unsubs = [
            self._boiler.add_listener(self._schedule),
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_state, event_filter=self._is_watched),
            async_track_time_interval(self.hass, self._tick, OBSERVE_INTERVAL, cancel_on_shutdown=True),
            async_track_time_interval(self.hass, self._async_save, SAVE_INTERVAL, cancel_on_shutdown=True),
        ]
        self._unsub_stop = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_stop)
        self._schedule()
        self._prune_if_due()

    async def async_stop(self) -> None:
        """Unsubscribe and write what there is."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None
        self._cancel_pending()
        await self._async_save()

    async def _on_stop(self, _event: Event) -> None:
        self._unsub_stop = None  # a one-time listener removes itself
        await self._async_save()

    # --------------------------------------------------------------------------
    # Observing
    # --------------------------------------------------------------------------

    @callback
    def _is_watched(self, event_data: dict) -> bool:
        watched = {zone.entity_id for zone in self._boiler.get_zone_entities()}
        watched.add(_boiler_entity(self.hass, self._boiler))
        return event_data.get("entity_id") in watched

    @callback
    def _on_state(self, _event: Event) -> None:
        self._schedule()

    @callback
    def _schedule(self) -> None:
        """Observe one second from now: a zone that is just being set up or reloaded is ready by then."""
        if self._pending is None:
            self._pending = async_call_later(self.hass, 1, HassJob(self._tick, cancel_on_shutdown=True))

    @callback
    def _cancel_pending(self) -> None:
        if self._pending is not None:
            self._pending()
            self._pending = None

    @callback
    def _tick(self, _now=None) -> None:
        self._cancel_pending()
        self.observe()

    @callback
    def observe(self) -> None:
        """Record the state of this moment."""
        try:
            boiler_entity = _boiler_entity(self.hass, self._boiler)
            state = self.hass.states.get(boiler_entity) if boiler_entity else None
            running = {STATE_ON: True, STATE_OFF: False}.get(state.state) if state else None
            zones = {
                zone.platform.config_entry.entry_id: ZoneReading(
                    zone.name,
                    zone.hvac_action == "heating",
                    zone.native_current_temperature,
                    zone.native_target_temperature,
                )
                for zone in self._boiler.get_zone_entities()
            }
            now = _now_ms()
            if now < self._last_seen:
                _LOGGER.warning(
                    "%s The clock stepped back %d s - the heating history restarts from here",
                    LOG_PREFIX, (self._last_seen - now) // 1000
                )
            self._last_seen = now
            for day, data in self._log.observe(now, running, zones):
                self._finished[day] = data
                self.hass.async_create_task(self._async_day_changed())
        except Exception:
            _LOGGER.exception("%s Recording the heating history FAILED", LOG_PREFIX)

    # --------------------------------------------------------------------------
    # Storage
    # --------------------------------------------------------------------------

    def _store(self, day: str) -> Store:
        return Store(self.hass, STORE_VERSION, f"{DOMAIN}.history_{day}")

    async def _async_load(self, day: str) -> tuple[Optional[dict], bool]:
        """The stored record of a day and whether the file could be read (a missing one can)."""
        try:
            return await self._store(day).async_load(), True
        except Exception:
            _LOGGER.exception("%s Reading the heating history of %s FAILED", LOG_PREFIX, day)
            return None, False

    async def _async_day_changed(self) -> None:
        """Adopt what is already stored for the new day, write the finished one, prune."""
        day = self._log.day
        # A day that is still waiting to be written (a clock step back) is newer than its file
        if day in self._finished:
            data, readable = self._finished.pop(day), True
        else:
            data, readable = await self._async_load(day)
        if readable:
            if data:
                self._log.merge(day, data)
            self._writable.add(day)
        await self._async_save()
        self._prune_if_due()

    async def _async_write(self, day: str, data: dict) -> bool:
        if day not in self._writable:
            return False
        try:
            await self._store(day).async_save(data)
            return True
        except Exception:
            _LOGGER.exception("%s Writing the heating history of %s FAILED", LOG_PREFIX, day)
            return False

    async def _async_save(self, _now=None) -> None:
        """Bring the record up to date and write it, with any finished day."""
        self.observe()
        for day, data in list(self._finished.items()):
            if await self._async_write(day, data):
                self._finished.pop(day, None)
        await self._async_write(self._log.day, self._log.data)
        self._prune_if_due()

    @callback
    def _prune_if_due(self) -> None:
        """Remove old days once per day and whenever the retention changes."""
        if DATA_COMMON_SETTINGS not in self.hass.data.get(DOMAIN, {}):
            return  # never delete on the fallback default
        due = (utc_day(_now_ms()), self.retention_days)
        if due != self._pruned:
            self._pruned = due
            self.hass.async_create_task(self._async_prune(due[1]))

    async def _async_prune(self, retention: int) -> None:
        try:
            cutoff = day_start_ms(utc_day(_now_ms())) - retention * DAY_MS
            for back in range(1, PRUNE_DEPTH_DAYS + 1):
                await self._store(utc_day(cutoff - back * DAY_MS)).async_remove()
        except Exception:
            _LOGGER.exception("%s Removing old heating history FAILED", LOG_PREFIX)

    # --------------------------------------------------------------------------
    # Reading
    # --------------------------------------------------------------------------

    async def _async_day(self, day: str) -> Optional[dict]:
        if day == self._log.day:
            return self._log.data
        if day in self._finished:
            return self._finished[day]
        data, _ = await self._async_load(day)
        return data

    async def async_query(self, start: int, end: int) -> dict:
        """The history between two times (epoch ms), limited to the retention."""
        self.observe()
        now = _now_ms()
        retention = self.retention_days
        start, end = max(start, now - retention * DAY_MS), min(end, now)
        days: list[dict] = []
        if start <= end:
            current = day_start_ms(utc_day(start)) - DAY_MS
            while current <= end:
                if data := await self._async_day(utc_day(current)):
                    days.append(data)
                current += DAY_MS
            # A run that was already going on keeps its real start: go back while it begins at a midnight
            current = day_start_ms(utc_day(start)) - DAY_MS
            while days and _runs_from(days[0], current) and current > now - (retention + 1) * DAY_MS:
                current -= DAY_MS
                if not (data := await self._async_day(utc_day(current))):
                    break
                days.insert(0, data)
        zones = {
            zone.platform.config_entry.entry_id: (zone.entity_id, zone.name)
            for zone in self._boiler.get_zone_entities()
        }
        return {"schema": HISTORY_SCHEMA, "retention_days": retention, **query(days, zones, start, end)}


def _runs_from(day: dict, midnight: int) -> bool:
    """True if something in this day record was already running at its midnight."""
    tracks = [day["boiler"], *day["zones"].values()]
    return any(track["on"] and track["on"][0][0] == midnight for track in tracks)


# ------------------------------------------------------------------------------
# Websocket API
# ------------------------------------------------------------------------------

@callback
def async_register_history_api(hass: HomeAssistant) -> None:
    """Register the history command (for every signed-in user)."""
    websocket_api.async_register_command(hass, websocket_history)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/history", vol.Required("start"): str, vol.Required("end"): str}
)
@websocket_api.async_response
async def websocket_history(hass: HomeAssistant, connection, msg: dict) -> None:
    """Answer a history request."""
    recorder: Optional[HistoryRecorder] = hass.data.get(DOMAIN, {}).get(DATA_HISTORY)
    if recorder is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "No heating history is being recorded")
        return
    start, end = dt_util.parse_datetime(msg["start"]), dt_util.parse_datetime(msg["end"])
    if (
        not start or not end or not start.tzinfo or not end.tzinfo
        or not timedelta(0) < end - start <= timedelta(days=MAX_QUERY_DAYS)
    ):
        connection.send_error(
            msg["id"], websocket_api.ERR_INVALID_FORMAT,
            f"start and end need a time zone, start < end and at most {MAX_QUERY_DAYS} days between them"
        )
        return
    try:
        result = await recorder.async_query(int(start.timestamp() * 1000), int(end.timestamp() * 1000))
    except Exception:
        _LOGGER.exception("%s Reading the heating history FAILED", LOG_PREFIX)
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, "Reading the heating history failed")
        return
    connection.send_result(msg["id"], result)
