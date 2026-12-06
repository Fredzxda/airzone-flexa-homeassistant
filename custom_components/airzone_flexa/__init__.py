"""Airzone Flexa config-entry lifecycle (development branch)."""


async def async_setup_entry(hass, entry):
    from homeassistant.exceptions import ConfigEntryNotReady
    from .runtime import AirzoneRuntime, RuntimeConfig
    from .installation import provision_once
    from .verified_store import StorageError

    try:
        config = RuntimeConfig.from_entry(entry)
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        raise ConfigEntryNotReady("Airzone entry has no validated controller configuration") from err
    token = entry.data.get("provision_token")
    if token is not None:
        try:
            await provision_once(hass, entry.entry_id, config, token)
        except (StorageError, ValueError, OSError) as err:
            # Claimed provisioning is not retried. The next setup routes
            # any incomplete journals through recovery, not initialization.
            raise ConfigEntryNotReady("Initial journal provisioning incomplete") from err
    runtime = AirzoneRuntime(hass, entry.entry_id, config)
    from .supervision import TransitionNotifications
    runtime.notifications = TransitionNotifications(
        hass, getattr(entry, "options", {}).get("notification_service", ""))
    runtime.auto_absence_enabled = (config.switch_id is not None and
        getattr(entry, "options", {}).get("automatic_absence_recovery") is True)
    await runtime.start()
    entry.runtime_data = runtime
    try:
        await hass.config_entries.async_forward_entry_setups(entry, ["climate", "select", "sensor", "binary_sensor", "button"])
    except BaseException:
        await runtime.close()
        entry.runtime_data = None
        raise
    return True


async def async_unload_entry(hass, entry):
    runtime = entry.runtime_data
    if not await hass.config_entries.async_unload_platforms(entry, ["climate", "select", "sensor", "binary_sensor", "button"]):
        return False
    await runtime.close()
    entry.runtime_data = None
    return True
