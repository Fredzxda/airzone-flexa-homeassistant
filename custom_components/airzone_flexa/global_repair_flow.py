"""Native global recovery UI; durable engines remain the only write authority."""
import hashlib
import json
import logging
from dataclasses import dataclass

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow

from .global_recovery_record import GlobalRecoveryRecord
from .global_power_repair import GlobalPowerRepair
from .global_journal_reconstruction import GlobalJournalReconstruction
from .global_settings_review import GlobalSettingsReview
from .global_settings_restoration import GlobalSettingsRestoration
from .global_obligation_retirement import GlobalObligationRetirement
from .global_recovery_release import GlobalRecoveryRelease
from .global_evidence_revision import GlobalEvidenceRevision
from .global_settings_revision import GlobalSettingsRevision
from .global_retirement_recheck import GlobalRetirementRecheck
from .global_late_peer_repair import GlobalLatePeerRepair
from .global_active_damage_revision import GlobalActiveDamageRevision
from .global_active_safety_repair import GlobalActiveSafetyRepair
from .global_active_peer_settings import GlobalActivePeerSettings
from .repair_settings import RepairError
from .settings_repair_flow import _custom, _describe
from .registers import ENABLED_MASK, NIGHT_MASK

_LOGGER = logging.getLogger(__name__)
PHASE_ACTIONS = {
    "archived": ("power", "evidence", "conflicts"),
    "power_confirmed": ("reconstruct", "evidence", "conflicts"),
    "reconstructing": ("reconstruct",),
    "reconstructed": ("approve", "peers"),
    "settings_approved": ("restore", "revise_settings", "peers"),
    "settings_restoring": ("restore", "revise_settings", "peers"),
    "settings_verified": ("retire", "revise_settings", "peers"),
    "retiring": ("retire", "retirement_recheck", "retirement_revision", "peers", "roll_forward"),
    "obligations_reconciled": ("release", "retirement_recheck", "retirement_revision", "peers"),
    "retirement_rechecking": ("retirement_recheck", "retirement_revision", "peers"),
    "releasing": ("release",),
}
ENGINE_ACTIONS = {
    "power": (GlobalPowerRepair, "preview", "confirm"),
    "reconstruct": (GlobalJournalReconstruction, "preview", "reconstruct"),
    "approve": (GlobalSettingsReview, "preview", "approve"),
    "restore": (GlobalSettingsRestoration, "preview", "restore"),
    "retire": (GlobalObligationRetirement, "preview", "retire"),
    "release": (GlobalRecoveryRelease, "preview", "release"),
    "evidence": (GlobalEvidenceRevision, "preview", "revise"),
    "conflicts": (GlobalEvidenceRevision, "conflict_preview", "review_conflicts"),
    "revise_settings": (GlobalSettingsRevision, "preview", "revise"),
    "retirement_recheck": (GlobalRetirementRecheck, "preview", "recheck"),
    "retirement_revision": (GlobalRetirementRecheck, "revision_preview", "revise"),
    "peers": (GlobalLatePeerRepair, "preview", "repair_peers"),
    "roll_forward": (GlobalLatePeerRepair, "preview", "repair_peers"),
    "damage": (GlobalActiveDamageRevision, "damage_preview", "revise_damage"),
    "safety": (GlobalActiveSafetyRepair, "safety_preview", "repair_safety"),
    "safety_revision": (GlobalActiveSafetyRepair, "revision_preview", "revise_safety"),
    "peer_approve": (GlobalActivePeerSettings, "settings_preview", "approve_settings"),
    "peer_restore": (GlobalActivePeerSettings, "settings_preview", "restore_settings"),
}
CHOICE_ACTIONS = {"approve", "revise_settings", "retirement_revision", "peer_approve"}


@dataclass(frozen=True)
class GlobalActionPreview:
    action: str
    record_digest: str
    payload: object
    attempt: int
    epoch: int


def _digest(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class GlobalRepairAdapter:
    def __init__(self, startup, verify_controller):
        self.startup = startup
        self.verify_controller = verify_controller
        self.record = GlobalRecoveryRecord(startup)

    async def route(self, result):
        try:
            record = await self.record.load(allow_peer_repair=True)
            if record is not None:
                return "global_recovery"
            diagnosis = await self.record.inspector.inspect()
            if diagnosis.journals[0].detail == "unsupported_manifest":
                return "global_blocked"
            if diagnosis.token is not None and any(
                    j.status in ("missing", "malformed") for j in diagnosis.journals):
                return "global_recovery"
            return "global_blocked" if result == "global_recovery" else result
        except Exception:
            return "global_blocked" if result == "global_recovery" else result

    async def _context(self):
        record = await self.record.load(allow_peer_repair=True)
        if record is None:
            diagnosis = await self.record.inspector.inspect()
            if diagnosis.journals[0].detail == "unsupported_manifest":
                raise RepairError("Known valid global record backup required")
            if diagnosis.matching_pending_on:
                return record, ("retry_on",)
            if diagnosis.token is None or not any(j.status in ("missing", "malformed")
                                                  for j in diagnosis.journals):
                raise RepairError("No accessible recoverable storage evidence")
            return record, ("archive",)
        try:
            marker = await self.startup.journal.raw_marker()
        except (RuntimeError, ValueError, KeyError, TypeError):
            marker = None
        if (marker is not None and marker["pending"]
                and marker["switch_id"] == self.startup.journal.switch_id):
            return record, ("retry_on",)
        active = record.get("peer_repair")
        if active is not None:
            if "safety_repair" in active:
                return record, ("safety", "safety_revision")
            actions = ("peer_restore", "peer_approve") if record.get("peer_settings_recheck") else ("peers",)
            if "advance" in active and not record.get("peer_settings_recheck"):
                actions += ("peer_approve",)
            return record, (*actions, "damage", "safety")
        actions = PHASE_ACTIONS.get(record["phase"])
        if actions is None:
            raise RepairError("Unsupported global phase")
        return record, actions

    async def actions(self):
        return (await self._context())[1]

    def _engine(self, action):
        cls, preview_method, apply_method = ENGINE_ACTIONS[action]
        engine = cls(self.startup) if cls is GlobalEvidenceRevision else cls(
            self.startup, self.verify_controller)
        return engine, preview_method, apply_method

    async def preview(self, action):
        record, actions = await self._context()
        if action not in actions:
            raise RepairError("Global recovery action no longer available")
        if action in ("archive", "retry_on"):
            payload = await self.record.inspector.inspect()
        else:
            engine, method, _ = self._engine(action)
            kwargs = {"roll_forward": True} if action == "roll_forward" else {}
            payload = await getattr(engine, method)(**kwargs)
        latest, allowed = await self._context()
        if latest != record or action not in allowed:
            raise RepairError("Global recovery phase changed")
        return GlobalActionPreview(action, _digest(record), payload,
            self.startup.attempt_id, self.startup.manager.maintenance_epoch)

    @staticmethod
    def sources(preview):
        data = preview.payload
        if preview.action == "approve":
            if data.preferred is not None:
                return ("saved_approval",)
            return tuple(c.source for c in data.candidates if c.compatible) + ("custom",)
        if preview.action in ("revise_settings", "peer_approve"):
            return ("live", "custom") if data.incompatible else ("resume",)
        if preview.action == "retirement_revision":
            return ("live", "custom")
        return ()

    async def apply(self, preview, *, confirmed, source=None, settings=None):
        if confirmed is not True or not isinstance(preview, GlobalActionPreview):
            raise RepairError("Explicit global confirmation required")
        record, actions = await self._context()
        action = preview.action
        if (action not in actions or _digest(record) != preview.record_digest
                or self.startup.attempt_id != preview.attempt):
            raise RepairError("Global confirmation superseded")
        if action == "archive":
            if preview.payload.matching_pending_on:
                raise RepairError("Pending ON has priority")
            await self.record.archive(preview.payload.token, confirmed=True)
            return "global_recovery"
        if action == "retry_on":
            if not preview.payload.matching_pending_on:
                raise RepairError("No matching pending ON")
            fresh = await self.record.inspector.inspect()
            if fresh != preview.payload:
                raise RepairError("Pending ON evidence changed")
            result = await self.startup.retry(expected_attempt=preview.attempt,
                                              expected_epoch=preview.epoch)
            if result == "retry_superseded":
                raise RepairError("Retry confirmation superseded")
            return result
        engine, _, method = self._engine(action)
        kwargs = {}
        if action in CHOICE_ACTIONS:
            if source not in self.sources(preview):
                raise RepairError("Invalid settings source")
            kwargs = {"source": source, "settings": settings}
            if action == "approve":
                kwargs["replace_previous"] = (preview.payload.previous is not None
                                                and preview.payload.preferred is None)
        elif source is not None or settings is not None:
            raise RepairError("Unexpected settings selection")
        return await getattr(engine, method)(preview.payload, confirmed=True, **kwargs)


def _settings_summary(values):
    return "\n".join(f"{z.zone}: {_describe(z)}" for z in values)


def _summary(preview):
    data = preview.payload
    lines = []
    for field in ("state", "mode", "old_mode", "ready", "present_zones", "names",
                  "changed", "actions", "expected_status"):
        value = getattr(data, field, None)
        if value is not None:
            lines.append(f"{field}: {value}")
    for journal in getattr(data, "journals", ()):
        lines.append(f"{journal.name}: {journal.status} ({journal.detail})")
    for field in ("live", "approved", "old_settings"):
        values = getattr(data, field, None)
        if values:
            lines.append(f"{field}:\n{_settings_summary(values)}")
    for candidate in getattr(data, "candidates", ()):
        lines.append(f"{candidate.source} ({'OK' if candidate.compatible else 'incompatible'}):\n"
                     + _settings_summary(candidate.settings))
    previous = getattr(data, "previous", None)
    if previous is not None and not previous.compatible:
        lines.append("Previous approval incompatible; replacement requires confirmation.")
    for conflict in getattr(data, "conflicts", ()):
        lines.append(conflict if isinstance(conflict, str) else f"{conflict.name}: {conflict.reason}")
    return "\n".join(lines) or preview.action


class GlobalRecoveryFlow(RepairsFlow):
    def __init__(self, bridge, issue_id, status):
        self.bridge = bridge
        # Keep the original issue identity even when HA replaces flow context.
        # Do not set RepairsFlow.issue_id (deprecated since HA 2026.12).
        self._bound_issue_id = issue_id
        self.status = status
        self.actions = ()
        self.preview = None
        self.selected_settings_source = None
        self.settings = None

    def _action_form(self, errors=None):
        return self.async_show_form(step_id="action", data_schema=vol.Schema({
            vol.Required("action", default=self.actions[0]): vol.In(self.actions)}),
            errors=errors)

    async def async_step_init(self, user_input=None):
        try:
            self.actions = await self.bridge.global_actions(self._bound_issue_id, self.status)
        except Exception:
            _LOGGER.debug("Global recovery actions unavailable", exc_info=True)
            return self.async_abort(reason="unavailable")
        return self._action_form()

    async def async_step_action(self, user_input=None):
        if not self.actions:
            return await self.async_step_init()
        if user_input is None:
            return self._action_form()
        action = user_input.get("action")
        if action not in self.actions:
            return self._action_form({"action": "invalid_source"})
        self.preview = None
        try:
            self.preview = await self.bridge.global_preview(self._bound_issue_id, self.status, action)
        except Exception:
            _LOGGER.debug("Global recovery preview unavailable", exc_info=True)
            return self._action_form({"base": "still_blocked"})
        self.selected_settings_source = None
        self.settings = None
        if GlobalRepairAdapter.sources(self.preview):
            return self._source_form()
        return self._confirm_form()

    def _source_form(self, errors=None):
        return self.async_show_form(step_id="source", data_schema=vol.Schema({
            vol.Required("source"): vol.In(GlobalRepairAdapter.sources(self.preview))}),
            description_placeholders={"summary": _summary(self.preview)}, errors=errors)

    async def async_step_source(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if user_input is None:
            return self._source_form()
        self.selected_settings_source = user_input.get("source")
        if self.selected_settings_source not in GlobalRepairAdapter.sources(self.preview):
            return self._source_form({"source": "invalid_source"})
        self.settings = None
        return self._custom_form() if self.selected_settings_source == "custom" else self._confirm_form()

    def _custom_form(self, errors=None):
        fields = {}
        for z in self.preview.payload.live:
            fields[vol.Required(f"zone_{z.zone}_target", default=z.target / 10)] = vol.All(
                vol.Coerce(float), vol.Range(min=z.minimum / 10, max=z.maximum / 10))
            fields[vol.Required(f"zone_{z.zone}_enabled", default=bool(z.state & ENABLED_MASK))] = bool
            fields[vol.Required(f"zone_{z.zone}_night", default=bool(z.state & NIGHT_MASK))] = bool
        return self.async_show_form(step_id="custom", data_schema=vol.Schema(fields),
            description_placeholders={"summary": _summary(self.preview)}, errors=errors)

    async def async_step_custom(self, user_input=None):
        if self.preview is None or self.selected_settings_source != "custom":
            return await self.async_step_init()
        if user_input is None:
            return self._custom_form()
        try:
            self.settings = tuple(_custom(z, {
                key: user_input[f"zone_{z.zone}_{key}"] for key in ("target", "enabled", "night")
            }) for z in self.preview.payload.live)
        except (ValueError, KeyError, TypeError):
            return self._custom_form({"base": "invalid_source"})
        return self._confirm_form()

    def _confirm_form(self, errors=None):
        summary = _summary(self.preview)
        if self.selected_settings_source is not None:
            summary += f"\nsource: {self.selected_settings_source}"
        if self.settings is not None:
            summary += "\n" + _settings_summary(self.settings)
        return self.async_show_form(step_id="confirm", data_schema=vol.Schema({
            vol.Required("confirmed", default=False): bool}), errors=errors,
            description_placeholders={"action": self.preview.action, "summary": summary})

    async def async_step_confirm(self, user_input=None):
        if self.preview is None:
            return await self.async_step_init()
        if user_input is None:
            return self._confirm_form()
        if user_input.get("confirmed") is not True:
            return self._confirm_form({"confirmed": "confirmation_required"})
        try:
            changed = await self.bridge.global_apply(self._bound_issue_id, self.status,
                self.preview, confirmed=True, source=self.selected_settings_source, settings=self.settings)
        except Exception:
            _LOGGER.debug("Global recovery action refused", exc_info=True)
            return self.async_abort(reason="unavailable")
        if not changed:
            return self.async_abort(reason="unavailable")
        return self.async_create_entry(data={})
