"""Home Assistant downloadable diagnostics; never disclose endpoint or journals."""
from .supervision import supervision


async def async_get_config_entry_diagnostics(hass, entry):
    runtime = entry.runtime_data
    return {"configuration": {"zones": list(runtime.config.zones),
                              "switch_configured": runtime.config.switch_id is not None,
                              "read_mode": runtime.poller.read_mode},
            "runtime": supervision(runtime)}
