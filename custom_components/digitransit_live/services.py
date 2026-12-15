"""Actions. The map card calls get_next_stop when a vehicle's details open, and again when its next stop changes."""

from __future__ import annotations

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .api import DigitransitError
from .const import ATTR_SERVICE_DATE, ATTR_STOP, ATTR_TRIP, DOMAIN, SERVICE_GET_NEXT_STOP
from .coordinator import DigitransitConfigEntry
from .vehicles import next_stop_details

GET_NEXT_STOP_SCHEMA = vol.Schema(
    {vol.Required(ATTR_TRIP): cv.string, vol.Required(ATTR_SERVICE_DATE): cv.date, vol.Required(ATTR_STOP): cv.string}
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def get_next_stop(call: ServiceCall) -> ServiceResponse:
        """A trip's stop and when the vehicle is there, as map feed popup rows: {"details": [rows]}."""
        entries: list[DigitransitConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries or entries[0].runtime_data.routing is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_available")
        runtime = entries[0].runtime_data
        try:
            stoptimes = await runtime.routing.trip_stoptimes(call.data[ATTR_TRIP], call.data[ATTR_SERVICE_DATE])
        except DigitransitError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="request_failed", translation_placeholders={"error": str(err)}
            ) from err
        return {"details": next_stop_details(stoptimes, call.data[ATTR_STOP], runtime.texts)}

    hass.services.async_register(
        DOMAIN, SERVICE_GET_NEXT_STOP, get_next_stop, schema=GET_NEXT_STOP_SCHEMA, supports_response=SupportsResponse.ONLY
    )
