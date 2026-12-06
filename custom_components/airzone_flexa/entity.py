"""Shared non-polling entity lifecycle for the native integration."""
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity


class AirzoneEntity(Entity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, runtime, suffix):
        self.runtime = runtime
        self._attr_unique_id = f"{runtime.config.controller_id}_{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={("airzone_flexa", runtime.config.controller_id)},
            name="Airzone Flexa", manufacturer="Airzone", model="Flexa 1.x")

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.runtime.subscribe(self.async_write_ha_state))
