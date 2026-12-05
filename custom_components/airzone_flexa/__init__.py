"""Airzone Flexa config-entry lifecycle (development branch)."""


async def async_setup_entry(hass, entry):
    from homeassistant.exceptions import ConfigEntryNotReady
    from .runtime import AirzoneRuntime, RuntimeConfig

    try:
        config = RuntimeConfig.from_entry(entry)
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        raise ConfigEntryNotReady("Airzone entry has no validated controller configuration") from err
    runtime = AirzoneRuntime(hass, entry.entry_id, config)
    await runtime.start()
    entry.runtime_data = runtime
    return True


async def async_unload_entry(hass, entry):
    runtime = entry.runtime_data
    await runtime.close()
    entry.runtime_data = None
    return True
