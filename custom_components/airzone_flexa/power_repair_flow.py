"""Native read-only diagnostics and explicit electrical journal reconstruction."""
import logging

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow

_LOGGER = logging.getLogger(__name__)


def _flag(value):
    return "?" if value is None else str(int(value))


class PowerRepairFlow(RepairsFlow):
    def __init__(self, bridge, issue_id, status):
        self.bridge = bridge
        self.expected_issue_id = issue_id
        self.status = status
        self.preview = None

    def _form(self, errors=None):
        d = self.preview.diagnostics
        # Stable language-neutral values; both translations explain them.
        placeholders = {
            "switch": self.preview.switch_id or "—",
            "state": d.switch_state,
            "controller": _flag(d.controller_confirmed),
            "configured": ", ".join(map(str, d.configured_zones)),
            "present": "?" if d.present_zones is None else
                (", ".join(map(str, d.present_zones)) or "—"),
            "mode": "?" if d.mode is None else str(d.mode),
            "checkpoint": _flag(d.checkpoint_present),
            "legacy": _flag(d.legacy_present),
            "damage": self.preview.damage,
        }
        if not d.ready:
            return self.async_show_form(step_id="check",
                data_schema=vol.Schema({}), description_placeholders=placeholders,
                errors=errors)
        return self.async_show_form(step_id="confirm",
            data_schema=vol.Schema({vol.Required("confirmed", default=False): bool}),
            description_placeholders=placeholders, errors=errors)

    async def async_step_init(self, user_input=None):
        try:
            self.preview = await self.bridge.preview(self.expected_issue_id, self.status)
        except Exception:
            _LOGGER.debug("Electrical journal preview unavailable", exc_info=True)
            return self.async_abort(reason="unavailable")
        return self._form()

    async def async_step_check(self, user_input=None):
        if self.preview is None or user_input is not None:
            return await self.async_step_init()
        return self._form()

    async def async_step_confirm(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if not self.preview.diagnostics.ready or user_input is None:
            return self._form()
        if user_input.get("confirmed") is not True:
            return self._form({"confirmed": "confirmation_required"})
        try:
            changed = await self.bridge.apply(self.expected_issue_id, self.status,
                confirmed=True, preview=self.preview)
        except Exception:
            _LOGGER.debug("Electrical journal repair refused or failed", exc_info=True)
            return self.async_abort(reason="unavailable")
        if not changed:
            return self._form({"base": "still_blocked"})
        return self.async_create_entry(data={})
