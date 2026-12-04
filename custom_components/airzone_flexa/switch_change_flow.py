"""Native Repairs confirmation for an explicitly identified replacement switch."""
import logging
import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow

_LOGGER = logging.getLogger(__name__)


class SwitchChangeFlow(RepairsFlow):
    def __init__(self, bridge, issue_id, status):
        self.bridge = bridge
        self.expected_issue_id = issue_id
        self.status = status
        self.preview = None

    def _form(self, errors=None):
        p = self.preview
        actions = ["power_restored_manually"]
        if p.can_use_switch:
            actions.append("use_new_switch")
        return self.async_show_form(step_id="confirm",
            data_schema=vol.Schema({
                vol.Required("action"): vol.In(actions),
                vol.Required("confirmed", default=False): bool}),
            description_placeholders={"old": p.old_switch or "—",
                "new": p.new_switch or "—", "state": p.state,
                "pending": str(int(p.pending_on and not p.retired)),
                "checkpoint": str(int(p.checkpoint_present)),
                "legacy": str(int(p.legacy_present))},
            errors=errors)

    async def async_step_init(self, user_input=None):
        try:
            self.preview = await self.bridge.preview(self.expected_issue_id, self.status)
        except Exception:
            _LOGGER.debug("Switch repair preview unavailable", exc_info=True)
            return self.async_abort(reason="unavailable")
        return self._form()

    async def async_step_confirm(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if user_input is None:
            return self._form()
        action = user_input.get("action")
        if action != "power_restored_manually" and (
                action != "use_new_switch" or not self.preview.can_use_switch):
            return self._form({"action": "invalid_action"})
        if user_input.get("confirmed") is not True:
            return self._form({"confirmed": "confirmation_required"})
        try:
            changed = await self.bridge.apply(self.expected_issue_id, self.status,
                confirmed=True, preview=self.preview, action=action)
        except Exception:
            _LOGGER.debug("Switch repair refused or failed", exc_info=True)
            return self.async_abort(reason="unavailable")
        if not changed:
            return self._form({"base": "still_blocked"})
        return self.async_create_entry(data={})
