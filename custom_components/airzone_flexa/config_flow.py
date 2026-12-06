"""Native read-only connection validation and explicit new installation flow."""
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from .command_manager import TransportError
from .installation import endpoint_identity, validate_connection, authorize_new
from .modbus_client import ModbusTransport
from .runtime import RuntimeConfig
from .verified_store import StorageError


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
            config = RuntimeConfig(controller_id, host, zones, switch_id, port, device_id)
        except (ValueError, KeyError, TypeError, AttributeError):
            return self._form(errors={"base": "invalid_configuration"})
        await self.async_set_unique_id(controller_id)
        self._abort_if_unique_id_configured()
        if switch_id is not None:
            state = self.hass.states.get(switch_id)
            if state is None or state.state != "on":
                return self._form(errors={"switch_id": "switch_not_on"})
        transport = ModbusTransport(host, port=port, device_id=device_id, gap=.2)
        try:
            await validate_connection(transport, zones)
        except (TransportError, OSError, TimeoutError, ValueError):
            return self._form(errors={"base": "cannot_validate"})
        finally:
            transport.close()
        try:
            token = await authorize_new(self.hass, config, confirmed=True)
        except (StorageError, OSError):
            return self._form(errors={"base": "storage_unavailable"})
        return self.async_create_entry(title=f"Airzone Flexa ({host})", data={
            "controller_id": controller_id, "host": host, "port": port,
            "device_id": device_id, "zones": list(zones), "switch_id": switch_id,
            "read_mode": "burst", "provision_token": token})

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

class AirzoneOptionsFlow(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        from .supervision import valid_notification_service
        errors = {}
        if user_input is not None:
            service = user_input.get("notification_service", "").strip()
            if not valid_notification_service(service):
                errors["notification_service"] = "invalid_notification_service"
            else:
                return self.async_create_entry(title="", data={
                    **self.config_entry.options, "notification_service": service,
                    "automatic_absence_recovery": (
                        self.config_entry.data.get("switch_id") is not None
                        and user_input.get("automatic_absence_recovery") is True)})
        fields = {vol.Required("notification_service", default=self.config_entry.options.get(
            "notification_service", "")): str}
        if self.config_entry.data.get("switch_id") is not None:
            fields[vol.Required("automatic_absence_recovery",
                default=self.config_entry.options.get("automatic_absence_recovery", False))] = bool
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields), errors=errors)
