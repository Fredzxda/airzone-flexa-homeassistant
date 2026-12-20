"""Native confirmation of a persisted manual recovery, never a new cut."""
from dataclasses import dataclass
import logging

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow

from .repair_settings import RepairError
from .settings_repair_flow import _describe

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManualPreview:
    checkpoint: object
    attempt: int
    epoch: int


class ManualRepair:
    def __init__(self, startup, verify_controller):
        self.startup = startup
        self.verify_controller = verify_controller

    async def _context(self):
        startup = self.startup
        manager = startup.manager
        if (startup.power is not None or startup.journal.switch_id is not None
                or "startup" not in manager.suspension_reasons
                or manager.suspension_reasons - {"startup", "maintenance", "health"}
                or manager.maintenance_owner is not None):
            raise RepairError("Blocked manual recovery required")
        await startup.inventory.validate()
        if (await startup.journal.pending() or await startup.legacy.load() is not None
                or await startup.incidents.current_incident() is not None
                or await startup.incidents.history_review_required()):
            raise RepairError("Separate recovery obligation")
        checkpoint = await startup.checkpoints.load()
        if checkpoint is None or checkpoint.stage not in ("prepared", "power_started"):
            raise RepairError("Manual confirmation no longer required")
        return ManualPreview(checkpoint, startup.attempt_id, manager.maintenance_epoch)

    async def preview(self):
        async with self.startup.lock:
            await self.startup.manager.drain()
            return await self._context()

    async def apply(self, preview, *, action, confirmed=False):
        if confirmed is not True or not isinstance(preview, ManualPreview):
            raise RepairError("Explicit manual confirmation required")
        if action not in ("restore", "cancel"):
            raise RepairError("Unsupported manual action")
        startup = self.startup
        manager = startup.manager
        async with startup.lock:
            await manager.drain()
            if await self._context() != preview:
                raise RepairError("Manual recovery preview changed")
            if action == "cancel" and preview.checkpoint.stage != "prepared":
                raise RepairError("Started recovery cannot be cancelled")
            # Establish the maintenance hold before removing startup. No
            # ordinary command can enter the handoff. The coordinator owns
            # maintenance and validates live zones/mode/limits independently.
            manager.suspend(reason="maintenance")
            manager.resume(reason="startup")
            try:
                owner = manager.begin_repair()
                try:
                    if not await self.verify_controller(owner):
                        raise RepairError("Controller identity not confirmed")
                finally:
                    manager.end_maintenance(owner, resolved=False)
                if action == "cancel":
                    await startup.recovery.cancel_manual(checkpoint=preview.checkpoint,
                                                         confirmed=True)
                    failures = []
                else:
                    failures = await startup.recovery.confirm_manual(
                        checkpoint=preview.checkpoint, confirmed=True)
            finally:
                manager.suspend(reason="startup")
            if failures:
                return "settings_recovery_required"
        return await startup.retry()


class ManualRecoveryFlow(RepairsFlow):
    def __init__(self, bridge, issue_id, status):
        self.bridge = bridge
        # Keep the original issue identity even when HA replaces flow context.
        # Do not set RepairsFlow.issue_id (deprecated since HA 2026.12).
        self._bound_issue_id = issue_id
        self.status = status
        self.preview_data = None

    def _form(self, errors=None):
        checkpoint = self.preview_data.checkpoint
        actions = ["restore"]
        if checkpoint.stage == "prepared":
            actions.append("cancel")
        return self.async_show_form(step_id="confirm", data_schema=vol.Schema({
            vol.Required("action", default="restore"): vol.In(actions),
            vol.Required("confirmed", default=False): bool}),
            description_placeholders={"mode": str(checkpoint.mode),
                "settings": "\n".join(f"{z.zone}: {_describe(z)}" for z in checkpoint.settings)},
            errors=errors)

    async def async_step_init(self, user_input=None):
        try:
            self.preview_data = await self.bridge.preview(self._bound_issue_id, self.status)
        except Exception:
            _LOGGER.debug("Manual recovery preview unavailable", exc_info=True)
            return self.async_abort(reason="unavailable")
        return self._form()

    async def async_step_confirm(self, user_input=None):
        if self.preview_data is None:
            return await self.async_step_init()
        if user_input is None:
            return self._form()
        if user_input.get("confirmed") is not True:
            return self._form({"confirmed": "confirmation_required"})
        try:
            changed = await self.bridge.apply(self._bound_issue_id, self.status,
                preview=self.preview_data, action=user_input.get("action"), confirmed=True)
        except Exception:
            _LOGGER.debug("Manual recovery refused", exc_info=True)
            return self.async_abort(reason="unavailable")
        if not changed:
            return self._form({"base": "still_blocked"})
        return self.async_create_entry(data={})
