"""No-rise guard: a zone that heats without its temperature rising falls back to limp mode (#34)."""
import logging
from datetime import datetime, timedelta, timezone

from homeassistant.components.persistent_notification import _async_get_or_create_notifications
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.smartheatzones.const import (
    CONF_BACKUP_SENSOR,
    CONF_RISE_WINDOW,
    CONF_RISE_WINDOW_RADIATOR,
    CONF_SENSOR_STALE_HOURS,
    EVENT_FAILSAFE,
    HEATING_MODE_RADIATOR,
    HEATING_MODE_UNDERFLOOR,
)
from custom_components.smartheatzones.rise_guard import RiseGuard, resolve_rise_window

from .test_failsafe import CLIMATE, LIMP_OFF, RELAY, SENSOR, commands, setup_zone
from .test_limp import run_minutes

BACKUP = "sensor.other"

T0 = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)


def seen(guard, minute, value, heating=True, source="primary"):
    """One observation at the given minute; True when the guard trips on it."""
    return guard.observe(heating, source, value, T0 + timedelta(minutes=minute))


def new_guard():
    return RiseGuard(timedelta(minutes=90))


def test_trips_after_a_full_window_without_rise():
    guard = new_guard()
    assert not seen(guard, 0, 21.0)
    assert not seen(guard, 89, 21.0)
    assert seen(guard, 90, 21.0)
    assert guard.tripped == ("primary", 21.0)
    assert not seen(guard, 200, 21.0)


def test_each_rise_starts_a_new_window():
    guard = new_guard()
    seen(guard, 0, 21.0)
    seen(guard, 60, 21.2)
    assert not seen(guard, 149, 21.2)
    assert seen(guard, 150, 21.2)


def test_rise_is_measured_from_the_lowest_value():
    guard = new_guard()
    seen(guard, 0, 21.0)
    seen(guard, 30, 20.6)
    seen(guard, 60, 20.8)
    assert not seen(guard, 149, 20.8)
    assert seen(guard, 150, 20.8)


def test_heating_off_or_source_change_restarts_the_window():
    guard = new_guard()
    seen(guard, 0, 21.0)
    seen(guard, 60, 21.0, heating=False)
    seen(guard, 61, 21.0)
    assert not seen(guard, 150, 21.0)
    assert seen(guard, 151, 21.0)

    guard = new_guard()
    seen(guard, 0, 21.0)
    seen(guard, 61, 21.0, source="backup")
    assert not seen(guard, 150, 21.0, source="backup")
    assert seen(guard, 151, 21.0, source="backup")


def test_restart_keeps_a_trip_and_reset_drops_it():
    guard = new_guard()
    seen(guard, 0, 21.0)
    seen(guard, 90, 21.0)
    guard.restart()
    assert guard.tripped is not None
    guard.reset()
    assert guard.tripped is None
    assert not seen(guard, 91, 21.0)


def test_without_a_window_or_reading_nothing_trips():
    for guard, value, source in ((RiseGuard(None), 21.0, "primary"), (new_guard(), None, "primary"), (new_guard(), 21.0, "none")):
        seen(guard, 0, value, source=source)
        assert not seen(guard, 500, value, source=source)


def test_recovery():
    guard = new_guard()
    seen(guard, 0, 21.0, source="backup")
    seen(guard, 90, 21.0, source="backup")
    assert not guard.recovered(None)
    assert guard.recovered(18.0)

    guard = new_guard()
    seen(guard, 0, 21.0)
    seen(guard, 90, 21.0)
    assert [guard.recovered(v) for v in (None, 21.0, 21.1, 21.2, 20.8)] == [False, False, False, True, True]


def test_resolve_rise_window(caplog):
    minutes = lambda value: timedelta(minutes=value)
    radiator, underfloor = HEATING_MODE_RADIATOR, HEATING_MODE_UNDERFLOOR
    assert resolve_rise_window({}, {}, radiator, "Z") == minutes(90)
    assert resolve_rise_window({}, {}, underfloor, "Z") == minutes(150)
    common = {CONF_RISE_WINDOW_RADIATOR: 120.0}
    assert resolve_rise_window(common, {}, radiator, "Z") == minutes(120)
    assert resolve_rise_window(common, {CONF_RISE_WINDOW: 45.0}, radiator, "Z") == minutes(45)
    assert resolve_rise_window(common, {CONF_RISE_WINDOW: 0}, radiator, "Z") is None
    assert resolve_rise_window({CONF_RISE_WINDOW_RADIATOR: 0}, {}, radiator, "Z") is None
    with caplog.at_level(logging.WARNING):
        assert resolve_rise_window(common, {CONF_RISE_WINDOW: "x"}, radiator, "Z") == minutes(120)
    assert "[Z]" in caplog.text


# ----------------------------------------------------------------------------------
# The guard in a running zone (window 60 min, limp duty 0 so that limp mode means "off")
# ----------------------------------------------------------------------------------


async def guarded_zone(hass, stale_hours, backup=False):
    """A zone heating from 19.0 °C; returns the recorded relay on/off calls."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    extra = {**LIMP_OFF, CONF_RISE_WINDOW: 60, CONF_SENSOR_STALE_HOURS: stale_hours}
    if backup:
        hass.states.async_set(BACKUP, "19.0")
        extra[CONF_BACKUP_SENSOR] = BACKUP
    await setup_zone(hass, temp="19.0", zone_extra=extra)
    return on, off


async def run_with_backup(hass, freezer, minutes):
    """Run minute by minute while the backup sensor keeps reporting the same value."""
    for _ in range(minutes // 10):
        await run_minutes(hass, freezer, 10)
        hass.states.async_set(BACKUP, "19.0", force_update=True)
        await hass.async_block_till_done()


async def report(hass, value):
    hass.states.async_set(SENSOR, value, force_update=True)
    await hass.async_block_till_done()


async def set_mode(hass, mode):
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": mode}, blocking=True)


def fault(hass):
    return hass.states.get(CLIMATE).attributes["sensor_fault"]


def notice(hass):
    return _async_get_or_create_notifications(hass)["smartheatzones_living_sensor"]["message"]


async def test_blind_backup_trips_the_guard_and_the_primary_releases_it(hass, freezer):
    events = async_capture_events(hass, EVENT_FAILSAFE)
    on, off = await guarded_zone(hass, stale_hours=0.5, backup=True)
    await run_with_backup(hass, freezer, 100)  # on the backup from minute 30, a full window from there

    attrs = hass.states.get(CLIMATE).attributes
    assert attrs["sensor_fault"] == "no_temperature_rise"
    assert attrs["sensor_source"] == "none"
    assert len(commands(off, RELAY)) == 1
    assert [e.data["state"] for e in events].count("no_rise") == 1
    assert BACKUP in notice(hass) and "60 minutes" in notice(hass) and "Limp mode" in notice(hass)

    before = len(commands(on, RELAY))
    await report(hass, "19.0")
    assert fault(hass) is None
    assert len(commands(on, RELAY)) == before + 1


async def test_primary_trip_is_released_only_by_a_changed_value(hass, freezer):
    hass.config.language = "hu"
    await guarded_zone(hass, stale_hours=24)
    await run_minutes(hass, freezer, 62)
    assert fault(hass) == "no_temperature_rise"
    assert "nem emelkedett" in notice(hass) and SENSOR in notice(hass)

    await report(hass, "19.1")
    assert fault(hass) == "no_temperature_rise"
    await report(hass, "19.2")
    assert fault(hass) is None


async def test_tripped_primary_that_goes_silent_stays_in_limp_mode(hass, freezer, caplog):
    await guarded_zone(hass, stale_hours=2, backup=True)  # the primary's only report is at minute 0
    await run_with_backup(hass, freezer, 130)
    attrs = hass.states.get(CLIMATE).attributes
    assert attrs["sensor_fault"] == "no_temperature_rise"
    assert attrs["sensor_source"] == "none"
    assert caplog.text.count("own sensor is now sensor_stale") == 1


async def test_switched_off_stays_off_and_switching_on_releases_the_trip(hass, freezer):
    on, off = await guarded_zone(hass, stale_hours=24)
    await run_minutes(hass, freezer, 62)
    before = len(commands(on, RELAY))

    await set_mode(hass, "off")
    await run_minutes(hass, freezer, 3)
    assert hass.states.get(CLIMATE).state == "off"
    assert len(commands(on, RELAY)) == before

    await set_mode(hass, "heat")
    await run_minutes(hass, freezer, 2)
    assert fault(hass) is None
    assert len(commands(on, RELAY)) == before + 1


async def test_rising_temperature_keeps_heating(hass, freezer):
    on, off = await guarded_zone(hass, stale_hours=2)
    await run_minutes(hass, freezer, 50)
    await report(hass, "19.2")
    await run_minutes(hass, freezer, 50)
    await report(hass, "19.4")
    await run_minutes(hass, freezer, 50)
    assert fault(hass) is None
    assert commands(off, RELAY) == []
