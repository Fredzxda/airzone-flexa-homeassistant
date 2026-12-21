"""Native HA Repairs adapter; runtime registration is explicit.

Repairs are views of durable obligations, not their source of truth.
Only narrowly defined actions are exposed; raw journals never reach the UI.
"""
import asyncio
import logging
from dataclasses import dataclass
from uuid import uuid4

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.helpers import issue_registry as ir

from .incident_journal_repair import IncidentJournalRepair
from .inventory_repair import InventoryRepair
from .repair_settings import RepairError
from .retry_fault import TransientRecoveryFailure
from .conflicting_settings_repair import ConflictingSettingsRepair
from .missing_settings_repair import MissingSettingsRepair
from .settings_repair_flow import SettingsRepairFlow
from .power_journal_repair import PowerJournalRepair
from .power_repair_flow import PowerRepairFlow
from .switch_change_repair import SwitchChangeRepair
from .switch_change_flow import SwitchChangeFlow
from .global_repair_flow import GlobalRepairAdapter, GlobalRecoveryFlow
from .manual_repair_flow import ManualRepair, ManualRecoveryFlow

_LOGGER = logging.getLogger(__name__)
DOMAIN = "airzone_flexa"
DATA_REPAIRS = "airzone_flexa_repair_bridges"
RETRY = {"retry_exhausted", "temporary_failure", "power_recovery_required",
         "settings_recovery_required", "inventory_repaired", "power_repaired", "switch_repaired"}
STORAGE = {"inventory_damage", "incident_journal_damage"}
SETTINGS = {"conflicting_settings", "settings_damage", "legacy_recovery", "interrupted_preparation"}
MANUAL = {"await_manual_confirmation"}
POWER = {"power_journal_damage", "switch_intervention"}
GLOBAL = {"global_recovery"}
ACTIONS = RETRY | STORAGE | SETTINGS | POWER | GLOBAL | MANUAL | {"incident_history_review"}
KNOWN = ACTIONS | {"switch_intervention", "incident", "conflicting_settings",
    "legacy_recovery", "interrupted_preparation", "await_manual_confirmation",
    "intervention_required", "settings_damage", "power_journal_damage",
    "waiting_retry", "recovering", "global_blocked"}
TERMINAL = {"normal", "degraded"}


@dataclass(frozen=True)
class RetryPreview:
    attempt_id: int
    maintenance_epoch: int


class RepairsBridge:
    """One current issue per loaded entry; runtime serializes publication.

    Issue IDs change when the action changes. An old dialog cannot resolve
    a newly published issue, even if HA deletes the old ID after completion.
    """

    def __init__(self, hass, entry_id, startup, *, automatic=None,
                 verify_settings_power=None, verify_power_controller=None):
        self.hass = hass
        self.entry_id = entry_id
        self.startup = startup
        self.automatic = automatic
        self.verify_settings_power = verify_settings_power
        self.verify_power_controller = verify_power_controller
        self.status = None
        self.issue_id = None
        self.lock = asyncio.Lock()
        self.closed = False
        bridges = hass.data.setdefault(DATA_REPAIRS, {})
        if entry_id in bridges:
            raise ValueError("Repair bridge already registered")
        bridges[entry_id] = self

    def publish(self, status, *, rotate=False):
        """Publish a trusted runtime result, not an arbitrary user selection."""
        if self.closed:
            raise RepairError("Repair bridge unloaded")
        if status in TERMINAL and "startup" not in self.startup.manager.suspension_reasons:
            self._remove()
            self.status = status
            return
        if status not in KNOWN:
            status = "intervention_required"
        if rotate or status != self.status or self.issue_id is None:
            self._remove()
            self.issue_id = f"recovery_{self.entry_id}_{uuid4().hex}"
        self.status = status
        fixable = (status in ACTIONS
                   and (status not in SETTINGS or self.verify_settings_power is not None)
                   and (status not in POWER | GLOBAL | MANUAL or self.verify_power_controller is not None))
        translation = status
        if not fixable and status in SETTINGS:
            translation = "settings_review_unavailable"
        elif not fixable and status in POWER:
            translation = "power_review_unavailable"
        elif not fixable and status in GLOBAL | MANUAL:
            translation = "global_blocked"
        ir.async_create_issue(self.hass, DOMAIN, self.issue_id,
            is_fixable=fixable, is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=translation,
            data={"entry_id": self.entry_id, "status": status},
            translation_placeholders={"entry_id": self.entry_id})

    def _remove(self):
        if self.issue_id is not None:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            self.issue_id = None

    def require_current(self, issue_id, status):
        if (self.closed or self.hass.data.get(DATA_REPAIRS, {}).get(self.entry_id) is not self
                or issue_id != self.issue_id or status != self.status
                or status not in ACTIONS
                or (status in SETTINGS and self.verify_settings_power is None)
                or (status in POWER | GLOBAL | MANUAL and self.verify_power_controller is None)
                or "startup" not in self.startup.manager.suspension_reasons):
            raise RepairError("Stale or unavailable repair")
        if self.automatic is not None and self.automatic.task is not None and not self.automatic.task.done():
            raise RepairError("Automatic recovery still active")
        if self.startup.manager.maintenance_owner is not None:
            raise RepairError("Recovery already active")

    def _storage_engine(self, status):
        if status == "inventory_damage":
            return InventoryRepair(self.startup)
        if status in ("incident_journal_damage", "incident_history_review"):
            return IncidentJournalRepair(self.startup)
        raise RepairError("Unsupported storage repair")

    def _settings_engine(self, status):
        zones = self.startup.checkpoints.identity["zones"]
        if status == "settings_damage":
            return MissingSettingsRepair(self.startup, zones, self.verify_settings_power)
        return ConflictingSettingsRepair(self.startup, zones, self.verify_settings_power,
            single_source={"legacy_recovery": "legacy",
                           "interrupted_preparation": "prepared"}.get(status))

    def _power_engine(self):
        return PowerJournalRepair(self.startup, self.startup.checkpoints.identity["zones"],
                                  self.verify_power_controller)

    def _switch_engine(self):
        return SwitchChangeRepair(self.startup, self.startup.checkpoints.identity["zones"],
                                  self.verify_power_controller)

    def _global_engine(self):
        return GlobalRepairAdapter(self.startup, self.verify_power_controller)

    async def global_actions(self, issue_id, status):
        async with self.lock:
            self.require_current(issue_id, status)
            if status not in GLOBAL:
                raise RepairError("Global issue required")
            return await self._global_engine().actions()

    async def global_preview(self, issue_id, status, action):
        async with self.lock:
            self.require_current(issue_id, status)
            if status not in GLOBAL:
                raise RepairError("Global issue required")
            return await self._global_engine().preview(action)

    async def global_apply(self, issue_id, status, preview, *, confirmed, source=None, settings=None):
        async with self.lock:
            self.require_current(issue_id, status)
            if status not in GLOBAL:
                raise RepairError("Global issue required")
            result = await self._global_engine().apply(preview, confirmed=confirmed,
                                                        source=source, settings=settings)
            self.publish(await self._route(result), rotate=True)
            return self.issue_id != issue_id

    async def _route(self, result):
        if (result in ("global_recovery", "intervention_required")
                and self.verify_power_controller is not None
                and getattr(self.startup, "inventory", None) is not None):
            return await self._global_engine().route(result)
        if result == "incident":
            active = (await self.startup.incidents.snapshot())["active"]
            if (active is not None and active["reason"] == "switch_changed"
                    and self.verify_power_controller is not None):
                return "switch_intervention"
            if active is not None and active["reason"] == "invalid_power" and self.verify_power_controller is not None:
                return "power_journal_damage"
            if (active is not None and active["reason"] == "invalid_settings"
                    and self.verify_settings_power is not None):
                return {"conflicting_settings": "conflicting_settings",
                        "missing_settings": "settings_damage"}.get(
                            active["evidence"].get("kind"), result)
        return result

    async def preview(self, issue_id, status):
        async with self.lock:
            self.require_current(issue_id, status)
            if status in MANUAL:
                return await ManualRepair(self.startup, self.verify_power_controller).preview()
            if status in RETRY:
                return RetryPreview(self.startup.attempt_id,
                                    self.startup.manager.maintenance_epoch)
            if status in STORAGE:
                return await self._storage_engine(status).preview()
            if status in SETTINGS:
                return await self._settings_engine(status).preview()
            if status == "switch_intervention":
                return await self._switch_engine().preview()
            if status in POWER:
                return await self._power_engine().preview(inspect_live=True)
            return None

    async def apply(self, issue_id, status, *, confirmed, preview=None, settings=None, action=None):
        if confirmed is not True:
            raise RepairError("Explicit confirmation required")
        async with self.lock:
            self.require_current(issue_id, status)
            if status in RETRY:
                if not isinstance(preview, RetryPreview):
                    raise RepairError("Missing retry preview")
                try:
                    result = await self.startup.retry(expected_attempt=preview.attempt_id,
                        expected_epoch=preview.maintenance_epoch)
                except TransientRecoveryFailure:
                    # Keep the durable obligation and expose a fresh retry
                    # rather than leaving a stale confirmation in the UI.
                    self.publish("temporary_failure", rotate=True)
                    return True
                if result == "retry_superseded":
                    raise RepairError("Retry preview superseded")
            elif status in MANUAL:
                try:
                    result = await ManualRepair(self.startup, self.verify_power_controller).apply(
                        preview, action=action, confirmed=True)
                except Exception:
                    # If a confirmed manual restore advanced durable stages,
                    # expose the ordinary retry rather than a stale manual form.
                    checkpoint = await self.startup.checkpoints.load()
                    if checkpoint is not None and checkpoint.stage not in ("prepared", "power_started"):
                        self.publish("settings_recovery_required", rotate=True)
                    raise
            elif status in STORAGE:
                if preview is None:
                    raise RepairError("Missing evidence preview")
                result = await self._storage_engine(status).apply(preview.token, confirmed=True)
            elif status in SETTINGS:
                if preview is None:
                    raise RepairError("Missing settings preview")
                result = await self._settings_engine(status).apply(
                    preview.incident_id, mode=preview.mode, settings=settings,
                    confirmed=True, expected_preview=preview)
            elif status == "switch_intervention":
                if preview is None:
                    raise RepairError("Missing switch identity preview")
                result = await self._switch_engine().apply(preview, action=action, confirmed=True)
            elif status in POWER:
                if preview is None:
                    raise RepairError("Missing electrical preview")
                result = await self._power_engine().apply(preview.incident_id,
                    confirmed=True, approved_switch=preview.switch_id,
                    expected_preview=preview)
            elif status == "incident_history_review":
                await self._storage_engine(status).prepare_settings_review(confirmed=True)
                result = "incident"
            else:
                raise RepairError("Unsupported repair")
            # A successful intermediate operation is not a resolved recovery.
            # Publish the next issue before the old flow completes.
            # A retry confirmation is single-use, even when the same fault
            # persists. Close this flow and publish a fresh issue for the next
            # deliberate attempt; queued confirmations cannot repeat it.
            self.publish(await self._route(result), rotate=status in RETRY | MANUAL)
            return self.issue_id != issue_id

    async def close(self):
        async with self.lock:
            self.closed = True
            self._remove()
            bridges = self.hass.data.get(DATA_REPAIRS, {})
            if bridges.get(self.entry_id) is self:
                del bridges[self.entry_id]


class RecoveryRepairFlow(RepairsFlow):
    def __init__(self, bridge, issue_id, status):
        self.bridge = bridge
        self.expected_issue_id = issue_id
        self.status = status
        self.preview_data = None
        self.presented = False

    def _form(self, *, errors=None):
        preview = self.preview_data
        placeholders = {}
        if preview is not None and self.status in STORAGE:
            # Numeric flags are deliberately language-neutral; translations
            # explain 1 = present, 0 = absent. Never include raw bytes or IDs.
            placeholders = {
                "power": str(int(preview.power_pending)),
                "checkpoint": str(int(preview.checkpoint_present)),
                "legacy": str(int(preview.legacy_present)),
            }
            if self.status == "inventory_damage":
                placeholders["incident"] = str(int(preview.incident_present))
                placeholders["history"] = str(int(preview.history_review_required))
        return self.async_show_form(step_id="confirm",
            data_schema=vol.Schema({vol.Required("confirmed", default=False): bool}),
            errors=errors, description_placeholders=placeholders)

    async def async_step_init(self, user_input=None):
        try:
            self.preview_data = await self.bridge.preview(self.expected_issue_id, self.status)
        except Exception:
            _LOGGER.debug("Recovery repair preview unavailable", exc_info=True)
            return self.async_abort(reason="unavailable")
        self.presented = True
        return self._form()

    async def async_step_confirm(self, user_input=None):
        if not self.presented:
            return await self.async_step_init()
        if user_input is None:
            return self._form()
        if user_input.get("confirmed") is not True:
            return self._form(errors={"confirmed": "confirmation_required"})
        try:
            changed = await self.bridge.apply(self.expected_issue_id, self.status,
                confirmed=True, preview=self.preview_data)
        except Exception:
            # Do not silently refresh approval evidence after a stale preview.
            # A new flow must show the current evidence before a new approval.
            _LOGGER.debug("Recovery repair action refused or failed", exc_info=True)
            return self.async_abort(reason="unavailable")
        if not changed:
            return self._form(errors={"base": "still_blocked"})
        return self.async_create_entry(data={})


class UnavailableRepairFlow(RepairsFlow):
    async def async_step_init(self, user_input=None):
        return self.async_abort(reason="unavailable")


async def async_create_fix_flow(hass, issue_id, data):
    """Resolve the current entry and issue; fail closed for stale registry data."""
    if not isinstance(data, dict):
        return UnavailableRepairFlow()
    entry_id, status = data.get("entry_id"), data.get("status")
    if not isinstance(entry_id, str) or not isinstance(status, str):
        return UnavailableRepairFlow()
    bridge = hass.data.get(DATA_REPAIRS, {}).get(entry_id)
    if bridge is None:
        return UnavailableRepairFlow()
    try:
        bridge.require_current(issue_id, status)
    except RepairError:
        return UnavailableRepairFlow()
    if status in MANUAL:
        return ManualRecoveryFlow(bridge, issue_id, status)
    if status in GLOBAL:
        return GlobalRecoveryFlow(bridge, issue_id, status)
    if status in SETTINGS:
        return SettingsRepairFlow(bridge, issue_id, status)
    if status == "switch_intervention":
        return SwitchChangeFlow(bridge, issue_id, status)
    if status in POWER:
        return PowerRepairFlow(bridge, issue_id, status)
    return RecoveryRepairFlow(bridge, issue_id, status)
