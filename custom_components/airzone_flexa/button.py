"""Explicit maintenance request; automatic electrical work remains optional."""
from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.entity import EntityCategory

from .entity import AirzoneEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MaintenanceRequest(entry.runtime_data),
                        AbandonRestoration(entry.runtime_data)])


class MaintenanceRequest(AirzoneEntity, ButtonEntity):
    _attr_translation_key = "maintenance_request"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:wrench"

    def __init__(self, runtime):
        super().__init__(runtime, "maintenance_request")

    @property
    def available(self):
        return self.runtime.maintenance_available

    async def async_press(self):
        await self.runtime.async_request_maintenance()

class AbandonRestoration(AirzoneEntity, ButtonEntity):
    _attr_translation_key = "abandon_restoration"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:backup-restore"

    def __init__(self, runtime):
        super().__init__(runtime, "abandon_restoration")

    @property
    def available(self):
        return self.runtime.abandon_restoration_available

    async def async_press(self):
        await self.runtime.async_abandon_restoration()
