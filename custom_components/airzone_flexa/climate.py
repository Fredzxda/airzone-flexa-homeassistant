"""Independent zone control; system HVAC mode is a separate shared selector."""
from decimal import Decimal, InvalidOperation

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.components.climate.const import PRESET_NONE, PRESET_SLEEP
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError

from .entity import AirzoneEntity
from .registers import (ZONE_STATE, ZONE_MIN, ZONE_MAX, ZONE_TARGET, ZONE_CURRENT,
                        ENABLED_MASK, NIGHT_MASK, decode_temperature, zone_address)


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = entry.runtime_data
    async_add_entities([AirzoneZone(runtime, zone) for zone in runtime.config.zones])


class AirzoneZone(AirzoneEntity, ClimateEntity):
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = .5
    _attr_precision = .5
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.AUTO]
    _attr_preset_modes = [PRESET_NONE, PRESET_SLEEP]
    _attr_supported_features = (ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF)

    def __init__(self, runtime, zone):
        super().__init__(runtime, f"zone_{zone}")
        self.zone = zone
        self._attr_name = f"Zone {zone}"

    def _word(self, offset):
        return self.runtime.display_sample(zone_address(self.zone, offset))

    def _temperature(self, offset):
        word = self._word(offset)
        return None if word is None else decode_temperature(word)

    @property
    def available(self):
        if not self.runtime.zone_display_available(self.zone):
            return False
        return self.min_temp <= self.max_temp

    @property
    def extra_state_attributes(self):
        return {"data_stale": self.available and not self.runtime.zone_available(self.zone),
                "control_ready": self.runtime.zone_available(self.zone),
                **self.runtime.command_attributes(self.zone)}

    @property
    def hvac_mode(self):
        word = self._word(ZONE_STATE)
        if word is None:
            return None
        return HVACMode.AUTO if word & ENABLED_MASK else HVACMode.OFF

    @property
    def preset_mode(self):
        word = self._word(ZONE_STATE)
        if word is None:
            return None
        return PRESET_SLEEP if word & NIGHT_MASK else PRESET_NONE

    @property
    def native_current_temperature(self):
        return self._temperature(ZONE_CURRENT)

    @property
    def native_target_temperature(self):
        return self._temperature(ZONE_TARGET)

    @property
    def min_temp(self):
        value = self._temperature(ZONE_MIN)
        return 18.0 if value is None else value

    @property
    def max_temp(self):
        value = self._temperature(ZONE_MAX)
        return 30.0 if value is None else value

    async def async_set_hvac_mode(self, hvac_mode):
        if hvac_mode not in self.hvac_modes:
            raise HomeAssistantError("Unsupported zone mode; use the shared system mode selector")
        await self.runtime.command(zone_address(self.zone, ZONE_STATE),
            value=ENABLED_MASK if hvac_mode == HVACMode.AUTO else 0,
            mask=ENABLED_MASK, zone=self.zone)

    async def async_turn_on(self):
        await self.async_set_hvac_mode(HVACMode.AUTO)

    async def async_turn_off(self):
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_preset_mode(self, preset_mode):
        if preset_mode not in self.preset_modes:
            raise HomeAssistantError("Unsupported Airzone preset")
        await self.runtime.command(zone_address(self.zone, ZONE_STATE),
            value=NIGHT_MASK if preset_mode == PRESET_SLEEP else 0,
            mask=NIGHT_MASK, zone=self.zone)

    async def async_set_temperature(self, **kwargs):
        if not self.runtime.zone_available(self.zone) or ATTR_TEMPERATURE not in kwargs:
            raise HomeAssistantError("Airzone temperature or zone unavailable")
        try:
            requested = Decimal(str(kwargs[ATTR_TEMPERATURE]))
            if not requested.is_finite() or requested % Decimal(".5"):
                raise ValueError
            minimum = decode_temperature(self.runtime.sample(zone_address(self.zone, ZONE_MIN)))
            maximum = decode_temperature(self.runtime.sample(zone_address(self.zone, ZONE_MAX)))
            if not Decimal(str(minimum)) <= requested <= Decimal(str(maximum)):
                raise ValueError
            raw = int(requested * 10) & 0xffff
        except (InvalidOperation, ValueError, TypeError) as err:
            raise HomeAssistantError("Temperature outside confirmed limits or 0.5 degree step") from err
        # The current limits originate from a fresh normal zone burst.
        # No fallback to unconfirmed default limits for control.
        await self.runtime.command(zone_address(self.zone, ZONE_TARGET),
            value=raw, zone=self.zone)
