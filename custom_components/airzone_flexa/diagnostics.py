"""Home Assistant downloadable diagnostics; never disclose endpoint or journals."""
from .supervision import supervision


async def async_get_config_entry_diagnostics(hass, entry):
    runtime = entry.runtime_data
    return {"configuration": {"zones": list(runtime.config.zones),
                              "switch_configured": runtime.config.switch_id is not None,
                              "read_mode": runtime.poller.read_mode,
                              "transport_mode": runtime.config.transport_mode,
                              "modbus_backend": runtime.config.modbus_backend,
                              "detailed_diagnostics": runtime.config.detailed_diagnostics,
                              "inter_operation_delay_ms": runtime.config.inter_operation_delay_ms},
            "transport_session": dict(getattr(runtime.transport, "events", {})),
            "runtime": supervision(runtime)}
