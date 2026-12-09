"""One global HVAC mode selector, shared by every zone."""
from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError

from .entity import AirzoneEntity
from .registers import SYSTEM_MODE, MODE_MASK

MODES = {"off": 0, "cool": 1, "fan": 3, "heat": 4}
READ_MODES = {value: key for key, value in MODES.items()} | {2: "heat"}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([AirzoneSystemMode(entry.runtime_data)])


class AirzoneSystemMode(AirzoneEntity, SelectEntity):
    _attr_translation_key = "system_mode"
    _attr_options = list(MODES)

    def __init__(self, runtime):
        super().__init__(runtime, "system_mode")

    @property
    def current_option(self):
        word = self.runtime.display_sample(SYSTEM_MODE)
        return None if word is None else READ_MODES.get(word & MODE_MASK)

    @property
    def available(self):
        return self.runtime.control_available and self.current_option is not None

    @property
    def extra_state_attributes(self):
        return {"data_stale": self.available and self.runtime.sample(SYSTEM_MODE) is None}

    async def async_select_option(self, option):
        if option not in MODES or not self.available or self.runtime.sample(SYSTEM_MODE) is None:
            raise HomeAssistantError("Airzone system mode unavailable or unsupported")
        await self.runtime.command(SYSTEM_MODE, value=MODES[option], mask=MODE_MASK)
