"""Airzone Flexa development integration."""
from homeassistant.exceptions import ConfigEntryNotReady


async def async_setup_entry(hass, entry):
    """Prevent installation until runtime implementation is ready."""
    raise ConfigEntryNotReady("Airzone Flexa runtime is not implemented yet")
