"""Development configuration flow; installation intentionally blocked."""
from homeassistant import config_entries


class AirzoneFlexaConfigFlow(config_entries.ConfigFlow, domain="airzone_flexa"):
    """Reserve the configuration flow until runtime is ready."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_abort(reason="development_only")
