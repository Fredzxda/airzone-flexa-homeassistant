"""Airzone Flexa development integration."""


async def async_setup_entry(hass, entry):
    """Prevent installation until runtime implementation is ready."""
    from homeassistant.exceptions import ConfigEntryNotReady

    raise ConfigEntryNotReady("Airzone Flexa runtime is not implemented yet")
