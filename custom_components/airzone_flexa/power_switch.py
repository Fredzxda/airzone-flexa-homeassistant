"""Home Assistant adapter for an explicitly selected switch entity."""
from homeassistant.const import STATE_ON, STATE_OFF


class EntityPowerSwitch:
    def __init__(self, hass, entity_id):
        if not entity_id.startswith("switch."):
            raise ValueError("Expected a switch entity")
        self.hass = hass
        self.entity_id = entity_id

    async def state(self):
        state = self.hass.states.get(self.entity_id)
        return state.state if state and state.state in (STATE_ON, STATE_OFF) else "unknown"

    async def set_power(self, enabled):
        await self.hass.services.async_call(
            "switch", "turn_on" if enabled else "turn_off",
            {"entity_id": self.entity_id}, blocking=True)
