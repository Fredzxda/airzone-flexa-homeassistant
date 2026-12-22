"""Tacto presence and electrical qualification; unknown is not absent."""
from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorDeviceClass
from homeassistant.helpers.entity import EntityCategory

from .entity import AirzoneEntity
from .registers import (ZONE_PRESENCE, ZONE_STATE, ENABLED_MASK, NIGHT_MASK,
                        SCHEDULE_DISABLED_MASK, presence_mask, zone_address)


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = entry.runtime_data
    entities = [TactoPresence(runtime, zone) for zone in runtime.config.zones]
    entities.extend(ZoneFlag(runtime, zone, key, mask)
                    for zone in runtime.config.zones for key, mask in ZONE_FLAGS)
    if runtime.guard is not None:
        entities.extend((PowerQualified(runtime), PowerRestartAuthorized(runtime)))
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
        return self.runtime.guard.electrically_qualified()


class PowerRestartAuthorized(AirzoneEntity, BinarySensorEntity):
    """Instantaneous guard status; never an independent authorization."""
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "power_restart_authorized"

    def __init__(self, runtime):
        super().__init__(runtime, "power_restart_authorized")

    @property
    def available(self):
        return self.runtime.started and not self.runtime.closed

    @property
    def is_on(self):
        return (self.runtime.control_available
                and self.runtime.guard.can_restart(self.runtime.power.clock()))


ZONE_FLAGS = (("zone_enabled", ENABLED_MASK), ("zone_night", NIGHT_MASK),
              ("zone_schedules_disabled", SCHEDULE_DISABLED_MASK))


class ZoneFlag(AirzoneEntity, BinarySensorEntity):
    """Expose confirmed state bits without polling or optimistic defaults."""
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime, zone, key, mask):
        super().__init__(runtime, f"{key}_{zone}")
        self.zone = zone
        self.mask = mask
        self._attr_translation_key = key
        self._attr_translation_placeholders = {"zone": str(zone)}

    @property
    def is_on(self):
        if not self.runtime.zone_available(self.zone):
            return None
        word = self.runtime.sample(zone_address(self.zone, ZONE_STATE))
        return None if word is None else bool(word & self.mask)

    @property
    def available(self):
        return self.is_on is not None
