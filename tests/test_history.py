"""The heating history recorder: storage, retention, restart and the websocket API."""
import logging
from datetime import timedelta

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.smartheatzones.const import CONF_HISTORY_DAYS, DOMAIN
from custom_components.smartheatzones.history_log import day_start_ms, utc_day

from .test_failsafe import BOILER, CLIMATE, RELAY, advance, setup_zone

OVERVIEW = "sensor.smartheatzones_overview"


def key_of(day: str) -> str:
    return f"{DOMAIN}.history_{day}"


def today() -> str:
    return dt_util.utcnow().strftime("%Y-%m-%d")


def days_ago(days: int) -> str:
    return (dt_util.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")


def stored(day: str, version: int = 1) -> dict:
    start = day_start_ms(day)
    return {
        "version": version,
        "minor_version": 1,
        "key": key_of(day),
        "data": {"boiler": {"cov": [[start, start + 1000]], "on": []}, "zones": {}},
    }


async def heating_zone(hass, freezer, **kwargs):
    """A zone that heats, with the boiler and relay switches reporting on."""
    zone = await setup_zone(hass, temp="19.0", **kwargs)
    hass.states.async_set(RELAY, "on")
    hass.states.async_set(BOILER, "on")
    await advance(hass, freezer, minutes=1)
    return zone


def entry(hass, title: str):
    return next(e for e in hass.config_entries.async_entries(DOMAIN) if e.title == title)


async def ask(hass_ws_client, hass, token=None, start=None, end=None):
    client = await (hass_ws_client(hass, token) if token else hass_ws_client(hass))
    now = dt_util.utcnow()
    await client.send_json_auto_id({
        "type": "smartheatzones/history",
        "start": start or (now - timedelta(hours=2)).isoformat(),
        "end": end or (now + timedelta(hours=1)).isoformat(),
    })
    return await client.receive_json()


async def test_heating_is_served_to_a_non_admin_user(hass, freezer, hass_ws_client, hass_read_only_access_token):
    await heating_zone(hass, freezer)
    await advance(hass, freezer, minutes=10)
    answer = await ask(hass_ws_client, hass, hass_read_only_access_token)
    assert answer["success"], answer
    result = answer["result"]
    assert result["schema"] == 1 and result["retention_days"] == 90
    assert len(result["boiler"]["periods"]) == 1
    zone = result["zones"][0]
    assert zone["entity_id"] == CLIMATE and zone["name"] == "Living"
    assert len(zone["periods"]) == 1
    assert zone["samples"][-1][1:] == [19.0, 21.0]


async def test_overview_announces_the_history(hass, freezer):
    await heating_zone(hass, freezer)
    assert hass.states.get(OVERVIEW).attributes["history_schema"] == 1


async def test_invalid_range_is_refused(hass, freezer, hass_ws_client):
    await heating_zone(hass, freezer)
    for start, end in (
        ("2026-12-14T00:00:00", "2026-12-14T12:00:00+00:00"),
        ("2026-12-14T12:00:00+00:00", "2026-12-14T12:00:00+00:00"),
    ):
        answer = await ask(hass_ws_client, hass, start=start, end=end)
        assert answer["success"] is False and answer["error"]["code"] == "invalid_format"


async def test_saved_every_five_minutes_and_on_stop(hass, freezer, hass_storage):
    freezer.move_to("2026-12-14 10:00:00+00:00")
    await heating_zone(hass, freezer)
    await advance(hass, freezer, minutes=6)
    first = hass_storage[key_of(today())]["data"]["boiler"]["cov"][-1][1]
    await advance(hass, freezer, minutes=2)
    assert await hass.config_entries.async_unload(entry(hass, "Common").entry_id)
    assert hass_storage[key_of(today())]["data"]["boiler"]["cov"][-1][1] > first


async def test_common_settings_save_is_not_a_second_start(hass, freezer, hass_ws_client):
    await heating_zone(hass, freezer)
    common = entry(hass, "Common")
    hass.config_entries.async_update_entry(common, data={**common.data, "hysteresis": 0.6})
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=2)
    result = (await ask(hass_ws_client, hass))["result"]
    for track in (result["boiler"], result["zones"][0]):
        assert len([p for p in track["periods"] if len(p) == 2]) == 1


async def test_restart_is_continued(hass, freezer, hass_ws_client):
    await heating_zone(hass, freezer)
    zone, common = entry(hass, "Living"), entry(hass, "Common")
    assert await hass.config_entries.async_unload(zone.entry_id)
    assert await hass.config_entries.async_unload(common.entry_id)
    await advance(hass, freezer, minutes=3)
    assert await hass.config_entries.async_setup(common.entry_id)
    if zone.state.value != "loaded":
        assert await hass.config_entries.async_setup(zone.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, minutes=2)
    result = (await ask(hass_ws_client, hass))["result"]
    for track in (result["boiler"], result["zones"][0]):
        assert len(track["coverage"]) == 2
        assert [len(p) for p in track["periods"]] == [2, 3]


async def test_unload_prunes_nothing_within_retention(hass, freezer, hass_storage):
    old = days_ago(200)
    hass_storage[key_of(old)] = stored(old)
    await setup_zone(hass, common_extra={CONF_HISTORY_DAYS: 365})
    assert await hass.config_entries.async_unload(entry(hass, "Common").entry_id)
    assert key_of(old) in hass_storage


async def test_unreadable_day_is_not_overwritten(hass, freezer, hass_storage, caplog):
    freezer.move_to("2026-12-14 10:00:00+00:00")
    hass_storage[key_of(today())] = stored(today(), version=2)
    with caplog.at_level(logging.ERROR):
        await heating_zone(hass, freezer)
        await advance(hass, freezer, minutes=6)
    assert "heating history" in caplog.text.lower()
    assert hass.states.get(CLIMATE).attributes["hvac_action"] == "heating"
    assert hass_storage[key_of(today())] == stored(today(), version=2)


async def test_old_days_are_removed(hass, freezer, hass_storage):
    old, kept = days_ago(91), days_ago(89)
    hass_storage[key_of(old)] = stored(old)
    hass_storage[key_of(kept)] = stored(kept)
    await setup_zone(hass)
    assert key_of(old) not in hass_storage and key_of(kept) in hass_storage


async def test_retention_is_saved_and_applied(hass, freezer, hass_storage, hass_ws_client):
    old = days_ago(40)
    hass_storage[key_of(old)] = stored(old)
    await setup_zone(hass)
    assert key_of(old) in hass_storage
    common = entry(hass, "Common")
    flow = await hass.config_entries.options.async_init(common.entry_id)
    assert CONF_HISTORY_DAYS in [str(k) for k in flow["data_schema"].schema]
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        user_input={"boiler_main": BOILER, "outdoor_temp_sensor": "sensor.outdoor", CONF_HISTORY_DAYS: 30},
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await advance(hass, freezer, minutes=6)
    assert key_of(old) not in hass_storage
    assert (await ask(hass_ws_client, hass))["result"]["retention_days"] == 30


async def test_the_config_flow_offers_the_retention(hass):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert flow["step_id"] == "common_settings"
    assert CONF_HISTORY_DAYS in [str(k) for k in flow["data_schema"].schema]


async def test_a_range_over_a_month_is_refused(hass, freezer, hass_ws_client):
    await heating_zone(hass, freezer)
    now = dt_util.utcnow()
    answer = await ask(hass_ws_client, hass, start=(now - timedelta(days=40)).isoformat(), end=now.isoformat())
    assert answer["success"] is False and answer["error"]["code"] == "invalid_format"


async def test_the_day_change_splits_the_files_at_midnight(hass, freezer, hass_storage):
    freezer.move_to("2026-12-14 23:56:00+00:00")
    await heating_zone(hass, freezer)
    for _ in range(5):
        await advance(hass, freezer, minutes=2)
    midnight = day_start_ms("2026-12-15")
    old = hass_storage[key_of("2026-12-14")]["data"]["boiler"]
    new = hass_storage[key_of("2026-12-15")]["data"]["boiler"]
    assert old["cov"][-1][1] == midnight and old["on"][-1][1] == midnight
    assert new["cov"][0][0] == midnight and new["on"][0][0] == midnight
    assert new["cov"][-1][1] > midnight
