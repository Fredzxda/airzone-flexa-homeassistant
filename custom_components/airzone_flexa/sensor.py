"""Read-only diagnostic sensors, based on existing runtime observations."""
from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.helpers.entity import EntityCategory

from .entity import AirzoneEntity
from .registers import (ZONE_PRESENCE, ZONE_STATE, ZONE_MIN, ZONE_MAX, ZONE_TARGET,
                        ZONE_MASTER, ZONE_CURRENT, decode_temperature, zone_address)
from .supervision import supervision


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = entry.runtime_data
    sensors = [AirzoneDiagnostic(runtime, key) for key in
        ("status", "health", "presence_bitmap", "operations", "errors",
         "success_rate", "mean_latency", "max_latency", "retry_count")]
    if runtime.guard is not None:
        sensors.append(AirzoneDiagnostic(runtime, "switch_status"))
    sensors.extend(AirzoneDiagnostic(runtime, "tacto_losses", zone=zone)
                   for zone in runtime.config.zones)
    sensors.extend(SystemRegister(runtime, address)
                   for address in range(25) if address != ZONE_PRESENCE)
    sensors.extend(ZoneRegister(runtime, zone, key, offset, temperature=temperature)
                   for zone in runtime.config.zones
                   for key, offset, temperature in ZONE_REGISTERS)
    async_add_entities(sensors)


class AirzoneDiagnostic(AirzoneEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime, key, *, zone=None):
        super().__init__(runtime, key if zone is None else f"{key}_{zone}")
        self.key = key
        self.zone = zone
        self._attr_translation_key = key
        if zone is not None:
            self._attr_translation_placeholders = {"zone": str(zone)}
        if key in ("operations", "errors", "tacto_losses"):
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        if key == "success_rate":
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_state_class = SensorStateClass.MEASUREMENT
        if key in ("mean_latency", "max_latency"):
            self._attr_native_unit_of_measurement = "ms"
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_entity_registry_enabled_default = False

    @property
    def available(self):
        return self.runtime.started and not self.runtime.closed

    @property
    def native_value(self):
        rt = self.runtime
        if self.key == "presence_bitmap":
            return rt.sample(ZONE_PRESENCE)
        if self.key == "tacto_losses":
            return rt.presence.tracker.records[self.zone].loss_count
        if self.key == "retry_count":
            return rt.automatic.retries
        if self.key == "status":
            return rt.bridge.status if rt.bridge and rt.bridge.status else rt.automatic.status
        if self.key == "health":
            return rt.poller.health.state
        if self.key == "switch_status":
            return rt.guard.state
        snapshot = rt.manager.statistics.cumulative_snapshot()
        operations = snapshot["operations"]
        if self.key == "operations":
            return sum(n for k, n in operations.items() if not k.endswith(".cancelled"))
        if self.key == "errors":
            return sum(n for k, n in operations.items() if k.endswith(".error"))
        if self.key == "success_rate":
            value = snapshot["success_rate"]
            return None if value is None else round(value * 100, 2)
        value = snapshot["mean_success_seconds" if self.key == "mean_latency"
                         else "max_success_seconds"]
        return None if value is None else round(value * 1000, 1)

class SystemRegister(AirzoneEntity, SensorEntity):
    """Expose raw confirmed unsigned words; no speculative register decoding."""
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "system_register"

    def __init__(self, runtime, address):
        super().__init__(runtime, f"system_register_{address}")
        self.address = address
        self._attr_translation_placeholders = {"address": str(address)}

    @property
    def available(self):
        return self.runtime.display_sample(self.address) is not None

    @property
    def native_value(self):
        return self.runtime.display_sample(self.address)

    @property
    def extra_state_attributes(self):
        return {"data_stale": self.available and self.runtime.sample(self.address) is None}


# Only documented offsets already included in the scheduled zone burst.
ZONE_REGISTERS = (
    ("zone_state_word", ZONE_STATE, False),
    ("zone_minimum", ZONE_MIN, True),
    ("zone_maximum", ZONE_MAX, True),
    ("zone_target", ZONE_TARGET, True),
    ("zone_master_word", ZONE_MASTER, False),
    ("zone_current", ZONE_CURRENT, True),
)


class ZoneRegister(AirzoneEntity, SensorEntity):
    """Read-only zone diagnostics; never create a new bus request."""
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, runtime, zone, key, offset, *, temperature=False):
        super().__init__(runtime, f"{key}_{zone}")
        self.zone = zone
        self.address = zone_address(zone, offset)
        self.temperature = temperature
        self._attr_translation_key = key
        self._attr_translation_placeholders = {"zone": str(zone)}
        if temperature:
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def native_value(self):
        if not self.runtime.zone_display_available(self.zone):
            return None
        word = self.runtime.display_sample(self.address)
        if word is None:
            return None
        return decode_temperature(word) if self.temperature else word

    @property
    def available(self):
        return self.native_value is not None

    @property
    def extra_state_attributes(self):
        return {"data_stale": self.available and (not self.runtime.zone_available(self.zone)
                                                  or self.runtime.sample(self.address) is None)}
