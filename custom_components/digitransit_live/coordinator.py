"""Coordinators: one per vehicle feed or stop (config subentry).

Vehicles arrive continuously over MQTT into a VehicleStore per feed id. Each
feed coordinator turns the recent reports into features every few seconds, and
writes the sensor only when something changed. Stop departures are polled from
the routing API.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import batched
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import DigitransitAuthError, DigitransitError, RoutingClient
from .const import (
    CONF_UPDATE_SECONDS,
    DEFAULT_DEPARTURE_UPDATE_SECONDS,
    DEFAULT_UPDATE_SECONDS,
    DOMAIN,
    MIN_DEPARTURE_UPDATE_SECONDS,
    MIN_UPDATE_SECONDS,
)
from .departures import DeparturesConfig, StopDepartures, parse_departures
from .geo import Area
from .mqtt import DigitransitMqtt
from .routes import TripRoute, parse_routes
from .texts import Texts
from .trails import Trails
from .vehicles import (
    MAX_SPEED_KMH,
    TRAIL_GAP_KM,
    VehicleExtras,
    VehicleFeedConfig,
    VehicleReport,
    VehicleStore,
    build_vehicle_features,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_STOP_GONE = "stop_gone"

# Trips whose routes are asked for in one request, some ten kilobytes each.
ROUTES_PER_REQUEST = 20
ROUTE_RETRY_SECONDS = 60


def stop_gone_issue_id(subentry_id: str) -> str:
    return f"{ISSUE_STOP_GONE}_{subentry_id}"


@dataclass
class DigitransitRuntimeData:
    texts: Texts
    # By feed id; feeds that use the same feed id share a store.
    stores: dict[str, VehicleStore]
    # None when there are no feeds, so there's nothing to subscribe to.
    mqtt: DigitransitMqtt | None
    # None without an API key, which stop departures, routes ahead and next stops need.
    routing: RoutingClient | None = None
    coordinators: dict[str, VehicleFeedCoordinator | DeparturesCoordinator] = field(default_factory=dict)


type DigitransitConfigEntry = ConfigEntry[DigitransitRuntimeData]


@dataclass(frozen=True)
class FeedData:
    features: list[dict[str, Any]]
    # Left out of comparisons, so an unchanged feed isn't written again just because time passed.
    updated: datetime = field(compare=False)


class VehicleFeedCoordinator(DataUpdateCoordinator[FeedData]):
    config_entry: DigitransitConfigEntry

    def __init__(self, hass: HomeAssistant, entry: DigitransitConfigEntry, subentry: ConfigSubentry) -> None:
        update_seconds = max(MIN_UPDATE_SECONDS, int(subentry.data.get(CONF_UPDATE_SECONDS, DEFAULT_UPDATE_SECONDS)))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {subentry.title}",
            update_interval=timedelta(seconds=update_seconds),
            always_update=False,
        )
        self.subentry = subentry
        self.feed_config = VehicleFeedConfig.from_data(subentry.data)
        self.trails: Trails | None = None
        if self.feed_config.trail_minutes:
            self.trails = Trails(self.feed_config.trail_minutes, MAX_SPEED_KMH, TRAIL_GAP_KM)
            entry.runtime_data.stores[self.feed_config.feed_id].trails.append((self.feed_config, self.trails))
        # By trip, None for a trip without a route to draw.
        self._routes: dict[str, TripRoute | None] = {}
        self._fetching_routes = False
        self._routes_retry_at = 0.0
        self._routes_failing = False

    @property
    def area(self) -> Area | None:
        return self.feed_config.area

    async def _async_update_data(self) -> FeedData:
        runtime = self.config_entry.runtime_data
        store = runtime.stores[self.feed_config.feed_id]
        max_age_seconds = self.feed_config.max_age_minutes * 60
        now = time.monotonic()

        connected = runtime.mqtt is not None and runtime.mqtt.connected
        heard_recently = store.last_received is not None and now - store.last_received <= max_age_seconds
        if not connected and not heard_recently:
            raise UpdateFailed("Not connected to the Digitransit MQTT broker")

        reports = store.recent(max_age_seconds, now)
        if self.feed_config.show_route_ahead and runtime.routing is not None:
            self._fetch_missing_routes(runtime.routing, reports, store.trips(), now)
        if self.trails:
            self.trails.forget_old(now)
        extras = VehicleExtras(self.trails, self._routes, next_stops=runtime.routing is not None)
        features = await self.hass.async_add_executor_job(build_vehicle_features, reports, self.feed_config, runtime.texts, extras)
        return FeedData(features=features, updated=dt_util.utcnow())

    def _fetch_missing_routes(self, routing: RoutingClient, reports: list[VehicleReport], trips: set[str], now: float) -> None:
        """Starts fetching the routes of new trips in the background, for the updates to come."""
        self._routes = {trip: route for trip, route in self._routes.items() if trip in trips}
        missing = {
            report.trip: report.service_date
            for report in reports
            if report.trip and report.service_date and report.trip not in self._routes and self.feed_config.includes(report)
        }
        if missing and not self._fetching_routes and now >= self._routes_retry_at:
            self._fetching_routes = True
            self.config_entry.async_create_background_task(self.hass, self._async_fetch_routes(routing, missing), f"{self.name} routes")

    async def _async_fetch_routes(self, routing: RoutingClient, trips: dict[str, date]) -> None:
        try:
            for batch in batched(trips.items(), ROUTES_PER_REQUEST, strict=False):
                answer = await routing.trip_routes(dict(batch))
                self._routes.update(await self.hass.async_add_executor_job(parse_routes, answer))
            if self._routes_failing:
                _LOGGER.info("Fetching routes for %s works again", self.name)
                self._routes_failing = False
        except DigitransitAuthError:
            # Asking again would be refused too. A new key sets the entry up again.
            self._routes_retry_at = math.inf
            self.config_entry.async_start_reauth(self.hass)
        except DigitransitError as err:
            # A warning when the outage starts, so a lasting one shows in the log without filling it.
            log = _LOGGER.debug if self._routes_failing else _LOGGER.warning
            log("Fetching routes for %s failed: %s", self.name, err)
            self._routes_failing = True
            self._routes_retry_at = time.monotonic() + ROUTE_RETRY_SECONDS
        finally:
            self._fetching_routes = False


class DeparturesCoordinator(DataUpdateCoordinator[StopDepartures]):
    """The next departures from one stop."""

    config_entry: DigitransitConfigEntry

    def __init__(self, hass: HomeAssistant, entry: DigitransitConfigEntry, subentry: ConfigSubentry) -> None:
        update_seconds = max(
            MIN_DEPARTURE_UPDATE_SECONDS,
            int(subentry.data.get(CONF_UPDATE_SECONDS, DEFAULT_DEPARTURE_UPDATE_SECONDS)),
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {subentry.title}",
            update_interval=timedelta(seconds=update_seconds),
        )
        self.subentry = subentry
        self.departures_config = DeparturesConfig.from_data(subentry.data)

    async def _async_update_data(self) -> StopDepartures:
        routing = self.config_entry.runtime_data.routing
        if routing is None:
            # Asks for a key in Home Assistant's repairs, as a rejected key does.
            raise ConfigEntryAuthFailed("Stop departures need a Digitransit API key")
        config = self.departures_config
        try:
            stop = await routing.stop_departures(config.router, config.stop_id, config.fetch_count)
        except DigitransitAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except DigitransitError as err:
            raise UpdateFailed(str(err)) from err
        issue_id = stop_gone_issue_id(self.subentry.subentry_id)
        if stop is None:
            # Stop ids change when a region renumbers its stops, and the old id then returns nothing.
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_STOP_GONE,
                translation_placeholders={"stop": self.subentry.title, "stop_id": config.stop_id},
            )
            raise UpdateFailed(f"Digitransit doesn't know stop {config.stop_id}")
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        return parse_departures(stop, config, self.config_entry.runtime_data.texts.language, dt_util.utcnow())
