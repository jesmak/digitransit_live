"""Setting up feeds, the sensors they create, and the broker connection."""

from __future__ import annotations

import time
from datetime import timedelta
from types import MappingProxyType

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry, ConfigSubentryData
from homeassistant.const import MATCH_ALL, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.digitransit_live.const import DOMAIN, ROUTING_API
from custom_components.digitransit_live.sensor import DeparturesSensor, MapFeedSensor

from .conftest import LAPPEENRANTA_AREA, TRIP_ID, FakeMqtt, vehicle_message


def feed_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Digitransit",
        data={"language": "fi"},
        subentries_data=[
            ConfigSubentryData(
                subentry_type="vehicles",
                title="Linja 4",
                unique_id=None,
                data={
                    "feed": "Lappeenranta",
                    "lines": ["4"],
                    "use_area": False,
                    "max_age_minutes": 2,
                    "update_seconds": 15,
                },
            ),
            ConfigSubentryData(
                subentry_type="vehicles",
                title="Keskusta",
                unique_id=None,
                data={
                    "feed": "Lappeenranta",
                    "lines": [],
                    "use_area": True,
                    "area": LAPPEENRANTA_AREA,
                    "max_age_minutes": 2,
                    "update_seconds": 15,
                },
            ),
            ConfigSubentryData(
                subentry_type="vehicles",
                title="Tampere",
                unique_id=None,
                data={"feed": "tampere", "lines": [], "use_area": False, "max_age_minutes": 2, "update_seconds": 15},
            ),
        ],
    )
    entry.add_to_hass(hass)
    return entry


async def refresh_all(entry: MockConfigEntry) -> None:
    for coordinator in entry.runtime_data.coordinators.values():
        await coordinator.async_refresh()


async def test_feeds_share_one_connection_and_write_map_feeds(hass: HomeAssistant, fake_mqtt: type[FakeMqtt]) -> None:
    entry = feed_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    [client] = fake_mqtt.instances
    assert client.feed_ids == ["Lappeenranta", "tampere"]
    assert hass.states.get("sensor.linja_4").state == STATE_UNKNOWN, "nothing has arrived yet"

    client.push(*vehicle_message(vehicle_id="1", line="4"))
    client.push(*vehicle_message(vehicle_id="2", line="1"))
    client.push(*vehicle_message(vehicle_id="3", line="4", latitude=61.3, longitude=28.9))
    client.push(*vehicle_message(feed="tampere", vehicle_id="t1", line="8A", mode="TRAM", color="1a4a8f"))
    await refresh_all(entry)
    await hass.async_block_till_done()

    line_4 = hass.states.get("sensor.linja_4")
    assert line_4.state == "2"
    assert line_4.attributes["map_feed_version"] == 1
    assert line_4.attributes["attribution"] == "Digitransit, CC BY 4.0"
    assert line_4.attributes["feed_type"] == "transit"
    assert line_4.attributes["list"]["sort"] == [{"key": "line", "label": "Linja", "property": "badge"}]
    assert (line_4.attributes["list"]["count"], line_4.attributes["list"]["count_one"]) == ("ajoneuvoa", "ajoneuvo")
    assert [feature["id"] for feature in line_4.attributes["geojson"]["features"]] == [
        "vehicle:Lappeenranta/1",
        "vehicle:Lappeenranta/3",
    ]

    centre = hass.states.get("sensor.keskusta")
    assert centre.state == "2"
    assert centre.attributes["area"] == {"center": [61.058, 28.186], "radius_km": 5.0}

    tampere = hass.states.get("sensor.tampere")
    assert tampere.state == "1"
    properties = tampere.attributes["geojson"]["features"][0]["properties"]
    assert (properties["kind"], properties["badge"], properties["color"]) == ("tram", "8A", "#1a4a8f")

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert client.stopped


@pytest.mark.parametrize("change", ["data", "subentry"])
async def test_a_change_saved_while_setting_up_is_applied(
    hass: HomeAssistant, fake_mqtt: type[FakeMqtt], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Digitransit", data={"language": "en"})
    entry.add_to_hass(hass)
    vehicles = ConfigSubentry(
        data=MappingProxyType({"feed": "Lappeenranta", "lines": ["4"], "use_area": False, "max_age_minutes": 2, "update_seconds": 15}),
        subentry_type="vehicles",
        title="Linja 4",
        unique_id=None,
    )
    forward = hass.config_entries.async_forward_entry_setups
    setups = []

    async def save_while_setting_up(entry: MockConfigEntry, platforms) -> None:
        # Saved as a flow would save it, before setup has added its update listener.
        if not setups:
            if change == "data":
                hass.config_entries.async_update_entry(entry, data={"language": "fi"})
            else:
                hass.config_entries.async_add_subentry(entry, vehicles)
        setups.append(entry.runtime_data)
        await forward(entry, platforms)

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", save_while_setting_up)
    # Not asserted: the reload may already be under way when the setup returns.
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(setups) == 2, "set up again with the change"
    if change == "data":
        assert entry.runtime_data.texts.language == "fi"
    else:
        assert vehicles.subentry_id in entry.runtime_data.coordinators


async def test_an_entry_left_on_swedish_is_switched_to_english(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Digitransit", data={"language": "sv"}, version=1, minor_version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.data["language"] == "en"
    assert entry.minor_version == 2


async def test_feeds_are_kept_out_of_the_recorder() -> None:
    assert MATCH_ALL in MapFeedSensor._unrecorded_attributes


async def test_an_unchanged_feed_is_not_written_again(
    hass: HomeAssistant, fake_mqtt: type[FakeMqtt], freezer: FrozenDateTimeFactory
) -> None:
    entry = feed_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    [client] = fake_mqtt.instances

    client.push(*vehicle_message(vehicle_id="1", line="4"))
    await refresh_all(entry)
    await hass.async_block_till_done()
    written = {entity_id: hass.states.get(entity_id).last_updated for entity_id in ("sensor.linja_4", "sensor.tampere")}

    # Later, so a written feed's updated attribute would differ.
    freezer.tick(timedelta(seconds=20))
    await refresh_all(entry)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.linja_4").last_updated == written["sensor.linja_4"], "no new reports"
    assert hass.states.get("sensor.tampere").last_updated == written["sensor.tampere"], "empty"


async def test_old_vehicles_are_dropped_and_a_silent_disconnected_feed_is_unavailable(
    hass: HomeAssistant, fake_mqtt: type[FakeMqtt]
) -> None:
    entry = feed_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    [client] = fake_mqtt.instances

    client.push(*vehicle_message(vehicle_id="old", line="4"), received_at=time.monotonic() - 600)
    client.push(*vehicle_message(vehicle_id="new", line="4"))
    await refresh_all(entry)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.linja_4").state == "1"

    client.connected = False
    await refresh_all(entry)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.linja_4").state == "1", "still hearing vehicles"
    assert hass.states.get("sensor.tampere").state == STATE_UNAVAILABLE, "disconnected and silent"


def route_entry(hass: HomeAssistant) -> MockConfigEntry:
    data = {"feed": "Lappeenranta", "lines": [], "use_area": False, "max_age_minutes": 2, "update_seconds": 15}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Digitransit",
        data={"language": "fi", "api_key": "key"},
        subentries_data=[
            ConfigSubentryData(subentry_type="vehicles", title="Bussit", unique_id=None, data=data | {"show_route_ahead": True})
        ],
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_trips_route_is_fetched_once(hass: HomeAssistant, fake_mqtt: type[FakeMqtt], routing_api: AiohttpClientMocker) -> None:
    entry = route_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    [client] = fake_mqtt.instances
    for _ in range(3):
        client.push(*vehicle_message(latitude=61.05, longitude=28.17))
        await refresh_all(entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get("sensor.bussit")
    assert state.state == "1", "a route isn't a vehicle"
    assert [feature["id"] for feature in state.attributes["geojson"]["features"]] == [
        "vehicle:Lappeenranta/90220",
        "vehicle:Lappeenranta/90220/ahead",
    ]
    assert len(routing_api.mock_calls) == 1
    assert f'"{TRIP_ID}"' in routing_api.mock_calls[0][2]["query"]


async def test_a_key_refused_for_routes_asks_for_a_new_one_once(
    hass: HomeAssistant, fake_mqtt: type[FakeMqtt], aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(ROUTING_API.format(router="finland"), status=401)
    entry = route_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for _ in range(2):
        fake_mqtt.instances[0].push(*vehicle_message())
        await refresh_all(entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [flow["context"]["source"] for flow in hass.config_entries.flow.async_progress()] == ["reauth"]
    assert len(aioclient_mock.mock_calls) == 1
    assert hass.states.get("sensor.bussit").state == "1", "the vehicles need no key"


async def test_routes_are_asked_for_20_at_a_time_and_again_a_minute_after_an_error(
    hass: HomeAssistant, fake_mqtt: type[FakeMqtt], aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    aioclient_mock.post(ROUTING_API.format(router="finland"), status=500)
    entry = route_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def requests_after_update(seconds: int) -> int:
        freezer.tick(seconds)
        for number in range(21):
            topic, payload = vehicle_message(vehicle_id=f"9{number:02}")
            fake_mqtt.instances[0].push(topic.replace("_090000_", f"_09{number:02}00_"), payload)
        await refresh_all(entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        return len(aioclient_mock.mock_calls)

    assert await requests_after_update(0) == 1, "the second batch waits too"
    assert await requests_after_update(30) == 1
    aioclient_mock.clear_requests()
    aioclient_mock.post(ROUTING_API.format(router="finland"), json={"data": {}})
    assert await requests_after_update(31) == 2
    assert [call[2]["query"].count("_093500_0") for call in aioclient_mock.mock_calls] == [20, 1]


async def test_routes_failing_for_a_while_warn_once(
    hass: HomeAssistant,
    fake_mqtt: type[FakeMqtt],
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    aioclient_mock.post(ROUTING_API.format(router="finland"), status=500)
    entry = route_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def update(seconds: int) -> None:
        freezer.tick(seconds)
        fake_mqtt.instances[0].push(*vehicle_message())
        await refresh_all(entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    await update(0)
    await update(61)
    assert len(aioclient_mock.mock_calls) == 2
    assert [record.levelname for record in caplog.records if "Fetching routes" in record.message] == ["WARNING", "DEBUG"]

    aioclient_mock.clear_requests()
    aioclient_mock.post(ROUTING_API.format(router="finland"), json={"data": {}})
    await update(61)
    assert len(aioclient_mock.mock_calls) == 1
    assert [record.levelname for record in caplog.records if "Fetching routes" in record.message] == ["WARNING", "DEBUG", "INFO"]


async def test_next_stop_action(hass: HomeAssistant, fake_mqtt: type[FakeMqtt], routing_api: AiohttpClientMocker) -> None:
    async def get_next_stop() -> dict:
        data = {"trip": TRIP_ID, "service_date": "2026-09-15", "stop": "Lappeenranta:3"}
        return await hass.services.async_call(DOMAIN, "get_next_stop", data, blocking=True, return_response=True)

    entry = route_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    [details] = (await get_next_stop())["details"]
    assert details["label"] == "Seuraava pysäkki"
    assert details["value"].startswith("Mäntylä ")

    hass.config_entries.async_update_entry(entry, data={"language": "fi"})
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await get_next_stop()


def departures_entry(hass: HomeAssistant, stop: str = "HSL:1020453", **data: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Digitransit",
        data={"language": "fi"} | data,
        subentries_data=[
            ConfigSubentryData(
                subentry_type="departures",
                title="Kauppatori (H0453)",
                unique_id=None,
                data={"router": "hsl", "stop": stop, "departures": 2, "lines": [], "update_seconds": 60},
            )
        ],
    )
    entry.add_to_hass(hass)
    return entry


async def test_departures_sensor(hass: HomeAssistant, routing_api: AiohttpClientMocker, fake_mqtt: type[FakeMqtt]) -> None:
    entry = departures_entry(hass, api_key="test-key")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert fake_mqtt.instances == [], "no vehicle feeds, no broker connection"
    state = hass.states.get("sensor.kauppatori_h0453")
    assert state.state == "2026-09-15T09:01:30+00:00", "the next departure's real-time estimate"
    assert state.attributes["device_class"] == "timestamp"
    assert state.attributes["departures_version"] == 1
    assert state.attributes["stop_name"] == "Kauppatori"
    assert state.attributes["stop_code"] == "H0453"
    assert [departure["line"] for departure in state.attributes["departures"]] == ["4", "16"]
    assert state.attributes["departures"][0]["delay"] == -30

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_stop_digitransit_no_longer_knows_raises_a_repair_until_it_is_fixed(
    hass: HomeAssistant, routing_api: AiohttpClientMocker
) -> None:
    entry = departures_entry(hass, api_key="test-key", stop="HSL:9999999")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    [subentry] = entry.subentries.values()
    issue_id = f"stop_gone_{subentry.subentry_id}"

    assert hass.states.get("sensor.kauppatori_h0453").state == STATE_UNAVAILABLE
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue.translation_key == "stop_gone"
    assert issue.translation_placeholders == {"stop": "Kauppatori (H0453)", "stop_id": "HSL:9999999"}

    # The stop's id is back, as when Digitransit's data comes back after a bad import.
    hass.config_entries.async_update_subentry(entry, subentry, data=subentry.data | {"stop": "HSL:1020453"})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kauppatori_h0453").state != STATE_UNAVAILABLE
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_removing_a_gone_stop_removes_its_repair(hass: HomeAssistant, routing_api: AiohttpClientMocker) -> None:
    entry = departures_entry(hass, api_key="test-key", stop="HSL:9999999")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    [subentry] = entry.subentries.values()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"stop_gone_{subentry.subentry_id}")

    hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    await hass.async_block_till_done()
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


async def test_removing_the_integration_removes_its_repairs(hass: HomeAssistant, routing_api: AiohttpClientMocker) -> None:
    entry = departures_entry(hass, api_key="test-key", stop="HSL:9999999")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


async def test_departures_are_kept_out_of_the_recorder() -> None:
    assert {"departures", "notices"} <= DeparturesSensor._unrecorded_attributes


async def test_a_refused_api_key_asks_for_a_new_one(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.post(ROUTING_API.format(router="hsl"), status=401)
    entry = departures_entry(hass, api_key="expired")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.kauppatori_h0453").state == STATE_UNAVAILABLE
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"


async def test_a_stop_without_an_api_key_asks_for_one(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry = departures_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.kauppatori_h0453").state == STATE_UNAVAILABLE
    assert aioclient_mock.call_count == 0
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"
