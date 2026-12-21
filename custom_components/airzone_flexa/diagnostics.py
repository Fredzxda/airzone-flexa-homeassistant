"""Home Assistant downloadable diagnostics; never disclose endpoint or journals."""
from .supervision import supervision


async def async_get_config_entry_diagnostics(hass, entry):
    runtime = entry.runtime_data
    result = {"configuration": {"zones": list(runtime.config.zones),
                              "switch_configured": runtime.config.switch_id is not None,
                              "read_mode": runtime.poller.read_mode,
                              "transport_mode": runtime.config.transport_mode,
                              "modbus_backend": runtime.config.modbus_backend,
                              "detailed_diagnostics": runtime.config.detailed_diagnostics,
                              "inter_operation_delay_ms": runtime.config.inter_operation_delay_ms},
            "transport_session": dict(getattr(runtime.transport, "events", {})),
            "runtime": supervision(runtime)}

    # Read only the durable stage, never the saved temperatures or identities.
    # A failed journal read must not prevent downloading other diagnostics.
    try:
        checkpoint = await runtime.journals.checkpoints.load()
        result["runtime"]["recovery_checkpoint"] = {
            "stage": None if checkpoint is None else checkpoint.stage,
            "readable": True,
        }
    except Exception:
        result["runtime"]["recovery_checkpoint"] = {"stage": None, "readable": False}
    executor = runtime.recovery.registers
    result["runtime"]["restoration_failure"] = executor.last_failure
    return result
