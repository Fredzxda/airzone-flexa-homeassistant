"""Tacto presence and electrical qualification; unknown is not absent."""
from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorDeviceClass
from homeassistant.helpers.entity import EntityCategory

from .entity import AirzoneEntity
from .registers import ZONE_PRESENCE, presence_mask


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = entry.runtime_data
    entities = [TactoPresence(runtime, zone) for zone in runtime.config.zones]
    if runtime.guard is not None:
        entities.append(PowerQualified(runtime))
    async_add_entities(entities)


class TactoPresence(AirzoneEntity, BinarySensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "tacto_presence"

    def __init__(self, runtime, zone):
        super().__init__(runtime, f"tacto_presence_{zone}")
        self.zone = zone
        self._attr_translation_placeholders = {"zone": str(zone)}

    @property
    def available(self):
        return self.runtime.sample(ZONE_PRESENCE) is not None

    @property
    def is_on(self):
        word = self.runtime.sample(ZONE_PRESENCE)
        return None if word is None else bool(word & presence_mask((self.zone,)))


class PowerQualified(AirzoneEntity, BinarySensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "power_qualified"

    def __init__(self, runtime):
        super().__init__(runtime, "power_qualified")

    @property
    def available(self):
        return self.runtime.started and not self.runtime.closed

    @property
    def is_on(self):
        return (self.runtime.control_available
                and self.runtime.guard.can_restart(self.runtime.power.clock()))
