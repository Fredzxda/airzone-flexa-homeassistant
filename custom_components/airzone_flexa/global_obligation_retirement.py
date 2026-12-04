"""Retire only globally verified obligations; keep archives and startup hold.

Targets are deterministic from the original archive, never inferred from an
already partially retired journal. Unrecognized incidents remain active.
"""
import base64
from dataclasses import dataclass

from .global_settings_restoration import GlobalSettingsRestoration
from .global_journal_reconstruction import _same_payload
from .incident_store import deferrable_settings, clone
from .repair_settings import RepairError


@dataclass(frozen=True)
class RetirementPreview:
    recovery_id: str
    token: str
    phase: str
    actions: tuple[tuple[str, str], ...]
    resolved: tuple[str, ...]
    retained: tuple[str, ...]
    history_review: str | None
    revision: int = 0


class GlobalObligationRetirement(GlobalSettingsRestoration):
    def _baseline(self, record):
        evidence, targets = self._plan(record)
        baseline = {}
        for name, store in self.record.inspector.stores.items():
            baseline[name] = targets[name] if name in targets else store._decode(
                base64.b64decode(evidence[name]["bytes"]))
        return evidence, baseline

    def _retirement_plan(self, record):
        evidence, baseline = self._baseline(record)
        incidents = self.startup.incidents.validate_payload(baseline["incidents"])
        records = ([incidents["active"]] if incidents["active"] is not None
                   else []) + incidents.get("deferred", [])
        # Late settings revision must not alter historical resolution receipts
        # or the deterministic targets of an already started retirement.
        approval = record.get("retirement_approval", record["settings_approval"])
        resolved, retained = [], []
        for incident in records:
            original = incident["evidence"]
            iid = incident["incident_id"]
            # Only known settings incidents and electrical interventions
            # bound to the confirmed switch can be retired here.
            recognized = deferrable_settings(incident)
            if incident["reason"] == "switch_changed":
                recognized = (original.get("kind") == "native_switch_change"
                    and "new_switch_id" in original
                    and original["new_switch_id"] == record["scope"]["switch_id"]
                    and isinstance(original.get("power_marker"), dict))
            elif incident["reason"] == "invalid_power":
                recognized = ("switch_id" in original
                    and original["switch_id"] == record["scope"]["switch_id"]
                    and _same_payload(original.get("replacement"), baseline["power"])
                    and isinstance(original.get("damage"), dict)
                    and original["damage"].get("kind") in ("missing", "corrupt"))
            if recognized and deferrable_settings(incident) and iid in incidents["repairs"]:
                # An existing durable approval must have been reconciled
                # explicitly, not merely overwritten by the global choice.
                recognized = approval["previous_incident"] == iid
                if recognized and not approval["reapproved"]:
                    recognized = (approval["source"] == "saved_approval" and
                        _same_payload(incidents["repairs"][iid],
                                      {"mode": approval["mode"], "settings": approval["settings"]}))
            (resolved if recognized else retained).append(incident)
        # A retained settings/unknown owner could depend on either snapshot.
        # Avoid retiring any related evidence until that owner is understood.
        if retained:
            return evidence, baseline, {}, tuple(r["incident_id"] for r in resolved), tuple(
                r["incident_id"] for r in retained), incidents.get("history_loss_review")
        for incident in resolved:
            if incident not in incidents["archives"]:
                incidents["archives"].append(clone(incident))
        history = incidents.pop("history_loss_review", None)
        incidents["active"] = None
        incidents.pop("deferred", None)
        # Keep historical repair records and all evidence unchanged. Record
        # provenance of the superseding global approval separately.
        receipts = incidents.setdefault("global_resolutions", {})
        if not isinstance(receipts, dict):
            raise RepairError("Invalid global resolution history")
        receipt = {"incident_ids": [r["incident_id"] for r in resolved],
                   "history_review": history, "approval": clone(approval),
                   "token": record["token"]}
        rid = record["recovery_id"]
        if rid in receipts and not _same_payload(receipts[rid], receipt):
            raise RepairError("Global resolution identity collision")
        receipts[rid] = receipt
        self.startup.incidents.validate_payload(incidents)
        return evidence, baseline, {"incidents": incidents,
            "restoration": {"settings": None}, "checkpoint": {"checkpoint": None}}, tuple(
            r["incident_id"] for r in resolved), (), history

    async def _retirement_progress(self, record, baseline, targets):
        if await self.record.load() != record or record["scope"] != self.record.inspector.scope():
            raise RepairError("Global retirement record or scope changed")
        actions = []
        for name, store in self.record.inspector.stores.items():
            async with store.lock:
                observed = await self._observe_locked(name, store)
                if observed.raw is None:
                    raise RepairError("Reconstructed journal unavailable: " + name)
                payload = store._decode(observed.raw)
                if name in targets and _same_payload(payload, targets[name]):
                    if record["phase"] == "settings_verified" and not _same_payload(
                            payload, baseline[name]):
                        raise RepairError("Unapproved prior retirement: " + name)
                    action = "done"
                elif _same_payload(payload, baseline[name]):
                    action = "write" if name in targets else "preserve"
                else:
                    raise RepairError("Journal changed during global retirement: " + name)
            actions.append((name, action))
        return tuple(actions)

    async def _verify_live(self, owner, record):
        marker = await self.startup.journal.raw_marker()
        if (marker is None or marker["pending"] or marker["switch_id"] != record["scope"]["switch_id"]):
            raise RepairError("Electrical obligation not resolved")
        mode, approved = self.startup.incidents._decode_repair(record["settings_approval"])
        live = await self.repair.read_live(owner=owner, mode=mode)
        if self._relevant(live) != self._relevant(approved):
            raise RepairError("Verified settings no longer match approval")

    async def _retirement_context(self, owner):
        record = await self.record.load()
        if record is None or record["phase"] not in ("settings_verified", "retiring"):
            raise RepairError("Verified global settings required")
        _, baseline, targets, resolved, retained, history = self._retirement_plan(record)
        actions = await self._retirement_progress(record, baseline, targets)
        await self._verify_live(owner, record)
        if await self._retirement_progress(record, baseline, targets) != actions:
            raise RepairError("Retirement evidence changed")
        return record, baseline, targets, RetirementPreview(record["recovery_id"],
            record["token"], record["phase"], actions, resolved, retained, history,
            record.get("settings_revision", 0))

    async def preview(self):
        async with self._owned() as (owner, _):
            return (await self._retirement_context(owner))[-1]

    async def retire(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, RetirementPreview):
            raise RepairError("Explicit retirement confirmation required")
        async with self._owned() as (owner, _):
            record, baseline, targets, current = await self._retirement_context(owner)
            if current != preview:
                raise RepairError("Retirement preview changed")
            if current.retained:
                raise RepairError("Separate unresolved incident requires review")
            if record["phase"] == "settings_verified":
                record = await self.record.advance_retirement(record, "retiring")
            # Archive resolution and preserve the original approvals before
            # retiring the two settings snapshots. The global and manifest
            # holds remain active throughout, including after a crash.
            for name in ("incidents", "restoration", "checkpoint"):
                await self._retirement_progress(record, baseline, targets)
                await self._verify_live(owner, record)
                if await self.record.load() != record:
                    raise RepairError("Global retirement record changed")
                store = self.record.inspector.stores[name]
                async with store.lock:
                    payload = await store.hass.async_add_executor_job(store._read_disk)
                    if _same_payload(payload, targets[name]):
                        continue
                    if not _same_payload(payload, baseline[name]):
                        raise RepairError("Retirement evidence changed: " + name)
                    await store._save_payload(targets[name])
            if any(action == "write" for _, action in
                   await self._retirement_progress(record, baseline, targets)):
                raise RepairError("Global retirement incomplete")
            await self._verify_live(owner, record)
            await self._retirement_progress(record, baseline, targets)
            await self.record.advance_retirement(record, "obligations_reconciled")
        return "global_recovery"
