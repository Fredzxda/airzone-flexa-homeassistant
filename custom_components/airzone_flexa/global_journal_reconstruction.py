"""Guarded, restartable reconstruction of globally archived journals.

No register writes or switch commands. Keep all readable settings and incident
payloads byte-for-byte; missing/malformed containers are provisional until
the global settings reconciliation completes. The manifest hold is written
first and must not be retired by this component.
"""
import base64
import json
from dataclasses import dataclass

from .global_power_repair import GlobalPowerRepair
from .global_recovery_record import latest_readable_peer
from .journal_inventory import JOURNALS
from .repair_settings import RepairError


def _same_payload(left, right):
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False)


@dataclass(frozen=True)
class ReconstructionPreview:
    recovery_id: str
    token: str
    phase: str
    actions: tuple[tuple[str, str], ...]
    power: object


class GlobalJournalReconstruction(GlobalPowerRepair):
    """Use the archived scope and deterministic targets, never current guesses."""

    def _plan(self, record):
        evidence = {j["name"]: j for j in record["evidence"]}
        stores = self.record.inspector.stores
        targets = {}
        # Unsupported versions/foreign identities/invalid readable payloads
        # need a specific evidence review. Do not silently discard them.
        for item in evidence.values():
            if item["status"] not in ("readable", "missing", "malformed"):
                raise RepairError("Unsupported or invalid archived journal: " + item["name"])
        inventory = evidence["inventory"]
        manifest = self.startup.inventory._manifest("ready")
        if inventory["status"] == "readable" and inventory["detail"] == "ready":
            manifest = stores["inventory"]._decode(base64.b64decode(inventory["bytes"]))
        # An independently visible persistent hold, even if the global record
        # is subsequently lost. Ordinary manifest validation rejects it.
        targets["inventory"] = {**manifest, "global_recovery_id": record["recovery_id"]}
        switch = record["scope"]["switch_id"]
        targets["power"] = {"pending": False, "switch_id": switch}
        if switch is not None:
            targets["power"]["incoherent"] = True
        for name, empty in (("checkpoint", {"checkpoint": None}),
                            ("restoration", {"settings": None})):
            if evidence[name]["status"] != "readable":
                previous = latest_readable_peer(record, name)
                targets[name] = (empty if previous is None else
                    stores[name]._decode(base64.b64decode(previous["bytes"], validate=True)))
        if evidence["incidents"]["status"] != "readable":
            previous = latest_readable_peer(record, "incidents")
            if previous is not None:
                targets["incidents"] = stores["incidents"]._decode(
                    base64.b64decode(previous["bytes"], validate=True))
                self.startup.incidents.validate_payload(targets["incidents"])
                return evidence, targets
            review_id = record["recovery_id"]
            review = {"incident_id": review_id, "reason": "invalid_settings",
                      "evidence": {"kind": "incident_history_loss",
                                   "global_recovery_id": review_id,
                                   "damage": evidence["incidents"]["status"]}}
            targets["incidents"] = {"version": 1,
                "controller_id": record["scope"]["controller_id"], "active": None,
                "archives": [review], "repairs": {}, "history_loss_review": review_id}
            self.startup.incidents.validate_payload(targets["incidents"])
        return evidence, targets

    async def _record_and_plan(self):
        record = await self.record.load()
        if record is None or record["phase"] not in ("power_confirmed", "reconstructing"):
            raise RepairError("Confirmed global electrical review required")
        if record["scope"] != self.record.inspector.scope():
            raise RepairError("Global recovery scope changed")
        return record, *self._plan(record)

    def _classify_progress(self, record, evidence, targets, name, store, observed):
        if observed.status in ("inaccessible", "oversized"):
            raise RepairError("Journal inaccessible: " + name)
        expected = (record["power_confirmation"]["power_digest"] if name == "power"
                    else evidence[name]["digest"])
        if observed.digest == expected:
            if observed.raw is None and observed.status != "missing":
                raise RepairError("Journal absence unconfirmed: " + name)
            if name in targets:
                if observed.status == "readable" and _same_payload(
                        store._decode(observed.raw), targets[name]):
                    return "done"
                return "write"
            return "preserve"
        if (record["phase"] in ("reconstructing", "reconstructed", "settings_approved",
                                "settings_restoring", "settings_verified")
                and name in targets and observed.raw is not None):
            try:
                payload = store._decode(observed.raw)
            except (RuntimeError, ValueError):
                pass
            else:
                if _same_payload(payload, targets[name]):
                    return "done"
        # A previously preserved readable peer may have been reconstructed
        # through a separately archived, explicitly confirmed late repair.
        if name not in targets and observed.raw is not None:
            for receipt in reversed(record.get("peer_repair_history", [])):
                if name in receipt["results"]:
                    if (observed.digest == receipt["results"][name]
                            and _same_payload(store._decode(observed.raw),
                                store._decode(base64.b64decode(evidence[name]["bytes"],
                                                               validate=True)))):
                        return "preserve"
                    break
        raise RepairError("Journal changed outside reconstruction: " + name)

    async def _observe_locked(self, name, store):
        return await store.hass.async_add_executor_job(
            self.record.inspector._observe, name, store)

    async def _progress(self, record, evidence, targets):
        actions = []
        power = None
        for name, store in self.record.inspector.stores.items():
            async with store.lock:
                observed = await self._observe_locked(name, store)
                action = self._classify_progress(record, evidence, targets, name, store, observed)
            actions.append((name, action))
            if name == "power":
                power = observed
        return tuple(actions), power

    async def _physical(self, owner, record, power):
        live = await self._describe(owner, record, power)
        if not live.ready:
            raise RepairError("Physical power or controller no longer confirmed")
        return live

    async def preview(self):
        async with self._owned() as (owner, _):
            record, evidence, targets = await self._record_and_plan()
            actions, power = await self._progress(record, evidence, targets)
            live = await self._physical(owner, record, power)
            return ReconstructionPreview(record["recovery_id"], record["token"],
                                         record["phase"], actions, live)

    async def reconstruct(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, ReconstructionPreview):
            raise RepairError("Explicit reconstruction confirmation required")
        async with self._owned() as (owner, _):
            record, evidence, targets = await self._record_and_plan()
            actions, power = await self._progress(record, evidence, targets)
            live = await self._physical(owner, record, power)
            if preview != ReconstructionPreview(record["recovery_id"], record["token"],
                                                 record["phase"], actions, live):
                raise RepairError("Reconstruction preview changed")
            if record["phase"] == "power_confirmed":
                record = await self.record.advance_reconstruction(record, "reconstructing")
            # Scope and exact archived byte digests form the deterministic plan.
            # A completed target is recognized on restart without reapplying it.
            for name in ("inventory", *JOURNALS):
                actions, power = await self._progress(record, evidence, targets)
                await self._physical(owner, record, power)
                if await self.record.load() != record:
                    raise RepairError("Global reconstruction record changed")
                store = self.record.inspector.stores[name]
                async with store.lock:
                    observed = await self._observe_locked(name, store)
                    action = self._classify_progress(record, evidence, targets, name, store, observed)
                    if action != "write":
                        continue
                    # Exact original bytes/absence were verified under this
                    # store lock, and the archive was verified before entering.
                    # Normal replacement APIs intentionally cannot handle all
                    # archived corruption cases; use the verified atomic save.
                    await store._save_payload(targets[name])
                    actual = await self._observe_locked(name, store)
                    if self._classify_progress(record, evidence, targets,
                                               name, store, actual) != "done":
                        raise RepairError("Reconstruction write not confirmed: " + name)
            actions, power = await self._progress(record, evidence, targets)
            await self._physical(owner, record, power)
            if any(action == "write" for _, action in actions):
                raise RepairError("Reconstruction incomplete")
            await self.record.advance_reconstruction(record, "reconstructed")
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
        return "global_recovery"
