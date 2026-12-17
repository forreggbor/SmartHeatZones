"""Safety behavior of a zone: sensor fail-safe, failed relay commands and startup state."""
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
)

from custom_components.smartheatzones.const import (
    CONF_BOILER_MAIN,
    CONF_HEATING_MODE,
    CONF_HYSTERESIS,
    CONF_IS_COMMON_SETTINGS,
    CONF_LIMP_ON,
    CONF_LIMP_PERIOD,
    CONF_OVERHEAT_PROTECTION,
    CONF_SCHEDULE,
    CONF_SENSOR,
    CONF_SENSOR_STALE_HOURS,
    CONF_ZONE_RELAYS,
    DATA_BOILER_MAIN,
    DOMAIN,
    ORPHAN_ZONE_RELEASE_DELAY,
)

SENSOR = "sensor.living_temp"
RELAY = "switch.living_relay"
BOILER = "switch.boiler"
CLIMATE = "climate.living"

# Limp mode heats in a clock-dependent cycle; tests about "a lost sensor means off" use a zero duty
LIMP_OFF = {CONF_LIMP_ON: 0, CONF_LIMP_PERIOD: 60}


async def setup_zone(
    hass: HomeAssistant,
    temp: str = "19.0",
    relay: str = "off",
    zone_extra: dict | None = None,
    common_extra: dict | None = None,
):
    """Create the common settings entry and one zone (target 21 °C, wall thermostat, 0.5 hysteresis)."""
    hass.states.async_set(SENSOR, temp)
    hass.states.async_set(RELAY, relay)
    hass.states.async_set(BOILER, "off")

    common = MockConfigEntry(
        domain=DOMAIN,
        title="Common",
        version=2,
        data={
            CONF_IS_COMMON_SETTINGS: True,
            CONF_BOILER_MAIN: BOILER,
            CONF_HYSTERESIS: 0.5,
            CONF_OVERHEAT_PROTECTION: 26.0,
            **(common_extra or {}),
        },
    )
    common.add_to_hass(hass)
    assert await hass.config_entries.async_setup(common.entry_id)

    zone = MockConfigEntry(
        domain=DOMAIN,
        title="Living",
        version=2,
        data={CONF_SENSOR: SENSOR, CONF_ZONE_RELAYS: [RELAY], CONF_SCHEDULE: [], **(zone_extra or {})},
    )
    zone.add_to_hass(hass)
    assert await hass.config_entries.async_setup(zone.entry_id)
    await hass.async_block_till_done()
    return zone


def commands(calls, entity_id):
    """Entity ids targeted by the recorded service calls."""
    return [c for c in calls if c.data.get("entity_id") == entity_id]


async def advance(hass, freezer, **delta):
    """Move the clock forward and let the interval listeners run."""
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_normal_control_still_works(hass, freezer):
    """Too cold -> relay on, warm enough -> relay off, no fault is reported."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0")
    assert len(commands(on, RELAY)) == 1

    hass.states.async_set(SENSOR, "23.0")
    await hass.async_block_till_done()
    assert len(commands(off, RELAY)) == 1
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] is None


async def test_unavailable_sensor_switches_heating_off_after_the_grace_period(hass, freezer):
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0", zone_extra=LIMP_OFF)
    assert len(commands(on, RELAY)) == 1

    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=5)
    assert commands(off, RELAY) == []  # still inside the grace period
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] is None

    await advance(hass, freezer, minutes=6)
    assert len(commands(off, RELAY)) == 1
    attrs = hass.states.get(CLIMATE).attributes
    assert attrs["sensor_fault"] == "sensor_unavailable"
    assert attrs["current_temperature"] is None


async def test_silent_sensor_switches_heating_off(hass, freezer):
    """A dead battery leaves the last value in place; no report for 2 hours is a fault."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0", zone_extra=LIMP_OFF)

    await advance(hass, freezer, hours=1, minutes=59)
    assert commands(off, RELAY) == []

    await advance(hass, freezer, minutes=2)
    assert len(commands(off, RELAY)) == 1
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] == "sensor_stale"


async def test_sensor_recovery_resumes_control(hass, freezer):
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0", zone_extra=LIMP_OFF)
    hass.states.async_set(SENSOR, "unavailable")
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=11)
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] == "sensor_unavailable"
    heating_commands = len(commands(on, RELAY))

    hass.states.async_set(SENSOR, "18.0")
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] is None
    assert len(commands(on, RELAY)) == heating_commands + 1  # cold again -> heating resumes


async def test_failed_relay_off_is_retried(hass, freezer):
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0")

    async def failing(call):
        raise HomeAssistantError("relay unreachable")

    hass.services.async_register("switch", "turn_off", failing)
    hass.states.async_set(SENSOR, "23.0")  # warm enough -> off command, which fails
    await hass.async_block_till_done()
    attrs = hass.states.get(CLIMATE).attributes
    assert attrs["relay_fault"] == [RELAY]
    boiler = hass.data[DOMAIN][DATA_BOILER_MAIN]
    assert boiler.get_boiler_state()["failed_action"] == "turn_off"

    off = async_mock_service(hass, "switch", "turn_off")  # the relay works again
    await advance(hass, freezer, minutes=1)
    assert len(commands(off, RELAY)) == 1
    assert len(commands(off, BOILER)) == 1
    assert hass.states.get(CLIMATE).attributes["relay_fault"] == []
    assert boiler.get_boiler_state()["failed_action"] is None


async def test_a_newer_decision_cancels_the_retry(hass, freezer):
    """The retry must never fight a newer decision (or a manual switch)."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0")

    async def failing(call):
        raise HomeAssistantError("relay unreachable")

    hass.services.async_register("switch", "turn_off", failing)
    hass.states.async_set(SENSOR, "23.0")
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).attributes["relay_fault"] == [RELAY]

    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set(SENSOR, "18.0")  # cold again: heating is wanted, the old off is obsolete
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=1)
    assert commands(off, RELAY) == []
    assert hass.states.get(CLIMATE).attributes["relay_fault"] == []


async def test_a_relay_left_on_before_startup_is_taken_over(hass, freezer):
    """After a restart a running relay must still be switched off when the room is warm."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="25.0", relay="on")
    assert len(commands(off, RELAY)) == 1


async def test_invalid_stored_values_do_not_break_the_entity(hass):
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    mock_restore_cache(hass, [State(CLIMATE, "heat", {"temperature": "abc", "preset_mode": "bogus"})])
    await setup_zone(hass, temp="21.0")
    attrs = hass.states.get(CLIMATE).attributes
    assert attrs["preset_mode"] == "auto"
    assert attrs["temperature"] == 21.0


async def test_the_silence_limit_is_a_zone_setting(hass, freezer):
    """A short limit trips early, a long one does not; both reflect the configured value."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0", zone_extra={CONF_SENSOR_STALE_HOURS: 0.5, **LIMP_OFF})
    assert hass.states.get(CLIMATE).attributes["sensor_stale_hours"] == 0.5

    await advance(hass, freezer, minutes=29)
    assert commands(off, RELAY) == []
    await advance(hass, freezer, minutes=2)
    assert len(commands(off, RELAY)) == 1
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] == "sensor_stale"


async def test_a_long_silence_limit_keeps_the_zone_running(hass, freezer):
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0", zone_extra={CONF_SENSOR_STALE_HOURS: 6.0})
    await advance(hass, freezer, hours=3)
    assert commands(off, RELAY) == []
    assert hass.states.get(CLIMATE).attributes["sensor_fault"] is None


async def test_the_silence_limit_defaults_to_two_hours(hass):
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="21.0")
    assert hass.states.get(CLIMATE).attributes["sensor_stale_hours"] == 2.0


async def test_an_invalid_silence_limit_falls_back_to_the_default(hass):
    """A damaged stored value must not disable the fail-safe."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="21.0", zone_extra={CONF_SENSOR_STALE_HOURS: "abc"})
    assert hass.states.get(CLIMATE).attributes["sensor_stale_hours"] == 2.0

    await hass.config_entries.async_unload(hass.config_entries.async_entries(DOMAIN)[-1].entry_id)
    await hass.async_block_till_done()
    await setup_zone(hass, temp="21.0", zone_extra={CONF_SENSOR_STALE_HOURS: 0})
    assert hass.states.get(CLIMATE).attributes["sensor_stale_hours"] == 2.0


async def test_the_options_form_offers_and_saves_the_silence_limit(hass):
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    zone = await setup_zone(hass, temp="21.0")

    result = await hass.config_entries.options.async_init(zone.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "zone"
    field = next(k for k in result["data_schema"].schema if str(k) == CONF_SENSOR_STALE_HOURS)
    assert field.default() == 2.0

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SENSOR: SENSOR,
            CONF_ZONE_RELAYS: [RELAY],
            CONF_SENSOR_STALE_HOURS: 3.5,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert zone.options[CONF_SENSOR_STALE_HOURS] == 3.5


async def test_a_reload_leaves_no_old_listeners_behind(hass):
    """After the options are saved the zone is reloaded; the old entity must not keep reacting."""
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    zone = await setup_zone(hass, temp="19.0", relay="on")

    assert await hass.config_entries.async_reload(zone.entry_id)
    await hass.async_block_till_done()

    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set(SENSOR, "23.0")  # warm enough: exactly one switch-off, not one per old entity
    await hass.async_block_till_done()
    assert len(commands(off, RELAY)) == 1


async def test_deleting_a_heating_zone_switches_the_boiler_off(hass, freezer):
    """Regression #26: the deleted zone's name must not keep the boiler running until a restart."""
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    zone = await setup_zone(hass, temp="19.0")
    boiler = hass.data[DOMAIN][DATA_BOILER_MAIN]
    assert boiler.get_active_zones() == ["Living"]

    assert await hass.config_entries.async_remove(zone.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, seconds=ORPHAN_ZONE_RELEASE_DELAY.total_seconds())
    assert boiler.get_active_zones() == []
    assert len(commands(off, BOILER)) == 1


async def test_reloading_a_heating_zone_keeps_the_boiler_on(hass, freezer):
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    zone = await setup_zone(hass, temp="19.0")
    hass.states.async_set(RELAY, "on")  # the relay was switched on by the zone
    boiler = hass.data[DOMAIN][DATA_BOILER_MAIN]

    assert await hass.config_entries.async_reload(zone.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, seconds=ORPHAN_ZONE_RELEASE_DELAY.total_seconds())
    assert boiler.get_active_zones() == ["Living"]
    assert commands(off, BOILER) == []


async def test_a_zone_watches_the_boiler_switch_from_setup(hass):
    """Regression #23: the boiler is followed even before any zone has asked for heat."""
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="23.0")  # warm: the zone does not heat

    hass.states.async_set(BOILER, "unavailable")
    await hass.async_block_till_done()
    hass.states.async_set(BOILER, "on")  # came back on after a reboot
    await hass.async_block_till_done()
    assert len(commands(off, BOILER)) == 1


async def test_the_overheat_limit_is_not_undone_by_the_same_reading(hass):
    """Regression #29: with the limit below the target, a reading over the limit must keep heating off."""
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(
        hass, temp="19.0",
        common_extra={CONF_OVERHEAT_PROTECTION: 20.5}, zone_extra={CONF_HEATING_MODE: "underfloor"},
    )
    assert len(commands(on, RELAY)) == 1

    for reading in ("20.6", "20.7"):
        hass.states.async_set(SENSOR, reading)
        await hass.async_block_till_done()
    assert len(commands(on, RELAY)) == 1  # never switched on again
    assert len(commands(off, RELAY)) == 1
    assert hass.states.get(CLIMATE).attributes["hvac_action"] == "idle"


async def test_piggyback_does_not_start_a_zone_over_its_overheat_limit(hass):
    on = async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="20.6", common_extra={CONF_OVERHEAT_PROTECTION: 20.5})  # below target 21

    zone = hass.data[DOMAIN][DATA_BOILER_MAIN].get_zone_entities()[0]
    await zone.check_piggyback_heating()  # another zone started the boiler
    assert commands(on, RELAY) == []


async def test_a_boiler_left_on_without_demand_is_switched_off_after_startup(hass, freezer):
    """Regression #30: no zone holds the boiler, but its switch is on (restart during heating)."""
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="23.0")  # warm zone, relay off
    hass.states.async_set(BOILER, "on")
    await hass.async_block_till_done()

    await advance(hass, freezer, minutes=1)  # first watchdog run
    assert len(commands(off, BOILER)) == 1


async def test_the_startup_check_keeps_a_boiler_a_zone_needs(hass, freezer):
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="19.0")  # cold zone: it holds the boiler
    hass.states.async_set(BOILER, "on")
    await advance(hass, freezer, minutes=1)
    assert commands(off, BOILER) == []


async def test_a_boiler_switched_on_by_hand_later_is_not_overridden(hass, freezer):
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    await setup_zone(hass, temp="23.0")
    await advance(hass, freezer, minutes=1)  # the startup check found the boiler off

    hass.states.async_set(BOILER, "on")  # switched on by hand
    await advance(hass, freezer, minutes=2)
    assert commands(off, BOILER) == []


async def test_zone_waits_for_the_common_settings_and_is_created_when_they_load(hass, freezer):
    """A zone set up before the common settings is retried, not left loaded without an entity (#37)."""
    hass.states.async_set(SENSOR, "19.0")
    hass.states.async_set(RELAY, "off")
    hass.states.async_set(BOILER, "off")
    common = MockConfigEntry(
        domain=DOMAIN, title="Common", version=2, disabled_by=ConfigEntryDisabler.USER,
        data={CONF_IS_COMMON_SETTINGS: True, CONF_BOILER_MAIN: BOILER, CONF_HYSTERESIS: 0.5, CONF_OVERHEAT_PROTECTION: 26.0},
    )
    common.add_to_hass(hass)
    zone = MockConfigEntry(
        domain=DOMAIN, title="Living", version=2,
        data={CONF_SENSOR: SENSOR, CONF_ZONE_RELAYS: [RELAY], CONF_SCHEDULE: []},
    )
    zone.add_to_hass(hass)
    await hass.config_entries.async_setup(zone.entry_id)
    await hass.async_block_till_done()
    assert zone.state is ConfigEntryState.SETUP_RETRY

    await hass.config_entries.async_set_disabled_by(common.entry_id, None)
    await hass.async_block_till_done()
    for _ in range(3):  # the retry timer may fire while the common settings are still starting
        await advance(hass, freezer, seconds=30)
        await hass.async_block_till_done(wait_background_tasks=True)
        if zone.state is ConfigEntryState.LOADED:
            break
    assert zone.state is ConfigEntryState.LOADED
    assert hass.states.get(CLIMATE) is not None and hass.states.get(CLIMATE).state != "unavailable"
