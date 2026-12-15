"""Digitransit Live: live public transport vehicles and stop departures from Digitransit.

One MQTT connection serves every vehicle feed. Each feed is a config subentry
with its own coordinator and sensor, and the sensor writes the Map Feed format
that map-feed-card draws. Stops are subentries too: their
departures are polled from the routing API with the entry's API key.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import RoutingClient
from .const import CONF_API_KEY, CONF_FEED, CONF_LANGUAGE, DOMAIN, LANGUAGES, SUBENTRY_DEPARTURES, SUBENTRY_VEHICLES
from .coordinator import (
    ISSUE_STOP_GONE,
    DeparturesCoordinator,
    DigitransitConfigEntry,
    DigitransitRuntimeData,
    VehicleFeedCoordinator,
    stop_gone_issue_id,
)
from .mqtt import DigitransitMqtt
from .services import async_setup_services
from .texts import async_load_texts
from .vehicles import VehicleReport, VehicleStore

PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: DigitransitConfigEntry) -> bool:
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        # An entry set to a language the integration no longer has would have no texts, so it falls back to English.
        data = dict(entry.data)
        if data.get(CONF_LANGUAGE) not in LANGUAGES:
            data[CONF_LANGUAGE] = "en"
        hass.config_entries.async_update_entry(entry, data=data, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DigitransitConfigEntry) -> bool:
    # A change saved before the update listener is added below has nothing to reload the entry, so it is looked for then.
    modified = entry.modified_at
    subentries = [subentry for subentry in entry.subentries.values() if subentry.subentry_type == SUBENTRY_VEHICLES]
    stores = {subentry.data[CONF_FEED]: VehicleStore() for subentry in subentries}

    @callback
    def handle_report(report: VehicleReport) -> None:
        if store := stores.get(report.feed_id):
            store.update(report)

    client = DigitransitMqtt(hass.loop, stores, handle_report) if stores else None
    api_key = entry.data.get(CONF_API_KEY)
    entry.runtime_data = DigitransitRuntimeData(
        texts=await async_load_texts(hass, entry.data[CONF_LANGUAGE]),
        stores=stores,
        mqtt=client,
        routing=RoutingClient(async_get_clientsession(hass), api_key) if api_key else None,
    )
    for subentry in subentries:
        entry.runtime_data.coordinators[subentry.subentry_id] = VehicleFeedCoordinator(hass, entry, subentry)
    departures = [
        DeparturesCoordinator(hass, entry, subentry)
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_DEPARTURES
    ]
    for coordinator in departures:
        entry.runtime_data.coordinators[coordinator.subentry.subentry_id] = coordinator
    # Removing a stop reloads the entry, so a repair issue for a stop that is no longer set up is dropped here.
    remove_stop_issues(hass, keep={stop_gone_issue_id(coordinator.subentry.subentry_id) for coordinator in departures})

    # Vehicle feed coordinators start updating when their sensors are added; until vehicles have arrived the state is
    # unknown. Departures are fetched once first, so their sensors start with a value; a stop that fails is unavailable.
    await asyncio.gather(*(coordinator.async_refresh() for coordinator in departures))
    if client is not None:
        client.start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Adding, changing or removing a feed or stop (subentry), or changing the settings, reloads everything.
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    if entry.modified_at != modified:
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


async def async_reload_entry(hass: HomeAssistant, entry: DigitransitConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


@callback
def remove_stop_issues(hass: HomeAssistant, keep: Collection[str] = ()) -> None:
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and issue_id.startswith(ISSUE_STOP_GONE) and issue_id not in keep:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_entry(hass: HomeAssistant, entry: DigitransitConfigEntry) -> None:
    remove_stop_issues(hass)


async def async_unload_entry(hass: HomeAssistant, entry: DigitransitConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and entry.runtime_data.mqtt is not None:
        await hass.async_add_executor_job(entry.runtime_data.mqtt.stop)
    return unloaded
