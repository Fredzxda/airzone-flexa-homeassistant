"""Native read-only connection validation and explicit new installation flow."""
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from .command_manager import TransportError
from .installation import endpoint_identity, validate_connection, authorize_new
from .modbus_client import create_transport, async_close_transport
from .runtime import RuntimeConfig
from .verified_store import StorageError
from .read_mode import (READ_MODES, READ_BURST, TRANSPORT_MODES, DEFAULT_TRANSPORT,
                        MIN_GAP_MS, MAX_GAP_MS, normalize_gap_ms,
                        DEFAULT_BACKEND, MODBUS_BACKENDS)


def _choice(values, key):
    return selector.SelectSelector(selector.SelectSelectorConfig(
        options=list(values), translation_key=key, mode=selector.SelectSelectorMode.DROPDOWN))


class AirzoneFlexaConfigFlow(config_entries.ConfigFlow, domain="airzone_flexa"):
    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        return AirzoneOptionsFlow()

    def _form(self, *, errors=None):
        return self.async_show_form(step_id="user", data_schema=vol.Schema({
            vol.Required("host"): str,
            vol.Required("port", default=502): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required("device_id", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=247)),
            vol.Required("zones"): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[str(z) for z in range(1, 7)], multiple=True)),
            vol.Optional("switch_id"): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="switch")),
            vol.Optional("read_mode", default=READ_BURST): _choice(READ_MODES, "read_mode"),
            vol.Optional("transport_mode", default=DEFAULT_TRANSPORT): _choice(TRANSPORT_MODES, "transport_mode"),
            vol.Optional("modbus_backend", default=DEFAULT_BACKEND): _choice(MODBUS_BACKENDS, "modbus_backend"),
            vol.Required("confirmed_new", default=False): bool,
        }), errors=errors)

    async def async_step_user(self, user_input=None):
        if user_input is None:
            return self._form()
        if user_input.get("confirmed_new") is not True:
            return self._form(errors={"confirmed_new": "confirmation_required"})
        try:
            from ipaddress import ip_address
            host = ip_address(user_input["host"].strip()).compressed
            port, device_id = user_input["port"], user_input["device_id"]
            zones = tuple(sorted(int(z) for z in user_input["zones"]))
            switch_id = user_input.get("switch_id") or None
            controller_id = endpoint_identity(host, port, device_id)
            config = RuntimeConfig(controller_id, host, zones, switch_id, port, device_id,
                                   user_input.get("read_mode", READ_BURST),
                                   user_input.get("transport_mode", DEFAULT_TRANSPORT),
                                   modbus_backend=user_input.get("modbus_backend", DEFAULT_BACKEND))
        except (ValueError, KeyError, TypeError, AttributeError):
            return self._form(errors={"base": "invalid_configuration"})
        await self.async_set_unique_id(controller_id)
        self._abort_if_unique_id_configured()
        if switch_id is not None:
            state = self.hass.states.get(switch_id)
            if state is None or state.state != "on":
                return self._form(errors={"switch_id": "switch_not_on"})
        transport = create_transport(host, port=port, device_id=device_id, gap=.2,
                                     transport_mode=config.transport_mode,
                                     modbus_backend=config.modbus_backend)
        try:
            try:
                await validate_connection(transport, zones)
            finally:
                await async_close_transport(transport)
        except (TransportError, OSError, TimeoutError, ValueError):
            return self._form(errors={"base": "cannot_validate"})
        try:
            token = await authorize_new(self.hass, config, confirmed=True)
        except (StorageError, OSError):
            return self._form(errors={"base": "storage_unavailable"})
        return self.async_create_entry(title=f"Airzone Flexa ({host})", data={
            "controller_id": controller_id, "host": host, "port": port,
            "device_id": device_id, "zones": list(zones), "switch_id": switch_id,
            "read_mode": config.read_mode, "transport_mode": config.transport_mode,
            "modbus_backend": config.modbus_backend,
            "provision_token": token})

    async def async_step_reconfigure(self, user_input=None):
        """Only electrical binding may change; retain endpoint, zones and IDs."""
        from homeassistant.exceptions import HomeAssistantError
        entry = self._get_reconfigure_entry()
        original = entry.data.get("switch_id")
        if not hasattr(self, "_original_switch"):
            self._original_switch = original
        errors = {}
        if user_input is not None:
            replacement = user_input.get("switch_id") or None
            if user_input.get("confirmed") is not True:
                errors["confirmed"] = "confirmation_required"
            elif original != self._original_switch:
                return self.async_abort(reason="reconfigure_stale")
            elif replacement == original:
                return self.async_abort(reason="reconfigure_successful")
            else:
                runtime = getattr(entry, "runtime_data", None)
                try:
                    if runtime is None:
                        raise HomeAssistantError("Runtime unavailable")
                    await runtime.async_prepare_switch_reconfigure(replacement)
                except (HomeAssistantError, StorageError, ValueError):
                    errors["base"] = "reconfigure_blocked"
                else:
                    # Preserve the consumed provisioning token. Old power
                    # marker remains authoritative until explicit Repairs.
                    return self.async_update_reload_and_abort(entry,
                        data_updates={"switch_id": replacement},
                        options={**entry.options, "automatic_absence_recovery": False})
        fields = {vol.Optional("switch_id", description={"suggested_value": original}):
            selector.EntitySelector(selector.EntitySelectorConfig(domain="switch")),
            vol.Required("confirmed", default=False): bool}
        return self.async_show_form(step_id="reconfigure",
            data_schema=vol.Schema(fields), errors=errors)

_NO_NOTIFICATION = "none"


def _notification_choices(hass, current):
    """List actual Mobile App actions, not notify entities.

    Preserve a configured destination even if its action is temporarily absent.
    Do not silently disable existing notifications during an unrelated edit.
    """
    from .supervision import valid_notification_service
    available = {f"notify.{name}" for name in hass.services.async_services().get("notify", {})
                 if valid_notification_service(f"notify.{name}")}
    if current and valid_notification_service(current):
        available.add(current)
    return [_NO_NOTIFICATION, *sorted(available)]


class AirzoneOptionsFlow(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        from homeassistant.exceptions import HomeAssistantError
        from .supervision import valid_notification_service
        entry = self.config_entry
        errors = {}
        current = RuntimeConfig.from_entry(entry)
        saved_service = entry.options.get("notification_service", "")
        choices = _notification_choices(self.hass, saved_service)
        if user_input is not None:
            selected = user_input.get("notification_service", _NO_NOTIFICATION)
            service = "" if selected == _NO_NOTIFICATION else selected
            read_mode = user_input.get("read_mode", current.read_mode)
            transport_mode = user_input.get("transport_mode", current.transport_mode)
            backend = user_input.get("modbus_backend", current.modbus_backend)
            detailed = user_input.get("detailed_diagnostics", current.detailed_diagnostics)
            fc04 = user_input.get("read_only_fc04", current.read_only_fc04)
            try:
                gap_ms = normalize_gap_ms(user_input.get("inter_operation_delay_ms",
                                                        current.inter_operation_delay_ms))
            except ValueError:
                gap_ms = None
            if not valid_notification_service(service) or selected not in choices:
                errors["notification_service"] = "invalid_notification_service"
            elif gap_ms is None:
                errors["inter_operation_delay_ms"] = "invalid_inter_operation_delay"
            elif (read_mode not in READ_MODES or transport_mode not in TRANSPORT_MODES
                    or backend not in MODBUS_BACKENDS or type(detailed) is not bool
                    or type(fc04) is not bool):
                errors["base"] = "invalid_communication"
            else:
                pending = {**entry.options, "notification_service": service,
                           "read_mode": read_mode, "transport_mode": transport_mode,
                           "modbus_backend": backend,
                           "read_only_fc04": fc04,
                           "detailed_diagnostics": detailed,
                           "inter_operation_delay_ms": gap_ms,
                           "automatic_absence_recovery": (
                               entry.data.get("switch_id") is not None
                               and user_input.get("automatic_absence_recovery") is True)}
                if pending == entry.options:
                    # No reload is guaranteed for unchanged options. Do not pause.
                    return self.async_create_entry(title="", data=pending)
                runtime = getattr(entry, "runtime_data", None)
                try:
                    if runtime is None:
                        raise HomeAssistantError("Runtime unavailable")
                    await runtime.async_prepare_communication_change()
                except (HomeAssistantError, StorageError, ValueError, TransportError):
                    errors["base"] = "communication_change_blocked"
                else:
                    # No automatic electrical recovery during a new backend
                    # or protocol experiment. Requalify it explicitly later.
                    if (backend != current.modbus_backend or transport_mode != current.transport_mode
                            or fc04 != current.read_only_fc04):
                        pending["automatic_absence_recovery"] = False
                    if transport_mode != current.transport_mode:
                        self._pending_options = pending
                        self._paused_runtime = runtime
                        return await self.async_step_transport()
                    return self.async_create_entry(title="", data=pending)
        fields = {
            vol.Required("read_mode", default=current.read_mode): _choice(READ_MODES, "read_mode"),
            vol.Required("transport_mode", default=current.transport_mode): _choice(TRANSPORT_MODES, "transport_mode"),
            vol.Required("modbus_backend", default=current.modbus_backend): _choice(MODBUS_BACKENDS, "modbus_backend"),
            vol.Required("inter_operation_delay_ms", default=current.inter_operation_delay_ms):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=MIN_GAP_MS, max=MAX_GAP_MS, step=1, unit_of_measurement="ms",
                    mode=selector.NumberSelectorMode.BOX)),
            vol.Optional("read_only_fc04", default=current.read_only_fc04): bool,
            vol.Required("detailed_diagnostics", default=current.detailed_diagnostics): bool,
            vol.Optional("notification_service", default=(saved_service if saved_service in choices
                         else _NO_NOTIFICATION)): _choice(choices, "notification_service")}
        if entry.data.get("switch_id") is not None:
            fields[vol.Required("automatic_absence_recovery",
                default=entry.options.get("automatic_absence_recovery", False))] = bool
        schema = vol.Schema(fields)
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

    async def async_step_transport(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input.get("confirmed") is not True:
                errors["confirmed"] = "confirmation_required"
            elif (getattr(self.config_entry, "runtime_data", None) is not self._paused_runtime
                  or self._paused_runtime.closed
                  or "startup" not in self._paused_runtime.manager.suspension_reasons):
                errors["base"] = "communication_change_blocked"
            else:
                return self.async_create_entry(title="", data=self._pending_options)
        return self.async_show_form(step_id="transport", data_schema=vol.Schema({
            vol.Required("confirmed", default=False): bool}), errors=errors,
            description_placeholders={"transport": self._pending_options["transport_mode"]})
