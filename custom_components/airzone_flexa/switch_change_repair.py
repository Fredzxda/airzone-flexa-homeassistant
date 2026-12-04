"""Native switch identity repair: only a known pending ON may be dispatched."""
from dataclasses import dataclass
import hashlib
import json

from .settings_repair_session import SettingsRepairSession
from .repair_settings import RepairError
from .switch_repair import SwitchRepair
from .incident_store import deferrable_settings
from .registers import ZONE_PRESENCE, SYSTEM_MODE, MODE_MASK


@dataclass(frozen=True)
class SwitchChangePreview:
    incident_id: str
    old_switch: str
    new_switch: str | None
    state: str
    pending_on: bool
    retired: bool
    can_use_switch: bool
    checkpoint_present: bool
    legacy_present: bool
    evidence_digest: str


class SwitchChangeRepair(SettingsRepairSession):
    def __init__(self, startup, zones, verify_controller):
        super().__init__(startup, zones, verify_controller)
        self.verify_controller = verify_controller
        self.journal = startup.journal

    def _replacement(self):
        marker = {"pending": False, "switch_id": self.journal.switch_id}
        if self.journal.switch_id is not None:
            marker["incoherent"] = True
        return marker

    async def _evidence(self, *, create=False):
        await self.startup.inventory.validate()
        marker = await self.journal.raw_marker()
        checkpoint = await self.startup.checkpoints.raw_checkpoint()
        legacy = await self.startup.legacy.load()
        current = await self.incidents.current_incident()
        active = (await self.incidents.snapshot())["active"]
        if current is None or (create and deferrable_settings(active)):
            if (not create or marker is None or marker["switch_id"] == self.journal.switch_id
                    or not (marker["pending"] or marker.get("incoherent") is True)):
                raise RepairError("No mismatched electrical obligation")
            current = await self.incidents.open_electrical("switch_changed",
                {"kind": "native_switch_change", "power_marker": marker,
                 "new_switch_id": self.journal.switch_id})
        record = (await self.incidents.snapshot())["active"]
        if (current.reason != "switch_changed" or record is None
                or record["incident_id"] != current.incident_id):
            raise RepairError("Separate or stale incident")
        evidence = record["evidence"]
        original = evidence.get("power_marker")
        if (evidence.get("kind") != "native_switch_change"
                or evidence.get("new_switch_id") != self.journal.switch_id
                or not isinstance(original, dict)
                or not isinstance(original.get("switch_id"), str)
                or original["switch_id"] == self.journal.switch_id
                or not (original.get("pending") is True or original.get("incoherent") is True)):
            raise RepairError("Switch identity or original evidence changed")
        retired = marker == self._replacement()
        if retired:
            if await self.incidents.archived_power(current) != original:
                raise RepairError("Missing archived electrical obligation")
        elif marker != original:
            raise RepairError("Power marker changed")
        return current, original, retired, checkpoint, legacy

    async def _describe(self, evidence):
        current, original, retired, checkpoint, legacy = evidence
        switch = None if self.startup.power is None else self.startup.power.switch
        bound = (self.journal.switch_id is not None and switch is not None
                 and getattr(switch, "entity_id", None) == self.journal.switch_id
                 and self.startup.power.switch_health is not None)
        state = "manual" if self.journal.switch_id is None else "unknown"
        if bound:
            state = await switch.state()
            state = state if state in ("on", "off") else "unknown"
        digest = hashlib.sha256(json.dumps(
            {"original": original, "checkpoint": checkpoint, "legacy": legacy},
            sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        # A retired marker never authorizes ON again. Manual verification is
        # required on a subsequent attempt after a partial completion.
        can_use = bound and original["pending"] is True and not retired
        return SwitchChangePreview(current.incident_id, original["switch_id"],
            self.journal.switch_id, state, original["pending"], retired,
            can_use, checkpoint is not None, legacy is not None, digest)

    async def preview(self):
        async with self._owned():
            return await self._describe(await self._evidence(create=True))

    async def apply(self, preview, *, action, confirmed=False):
        if confirmed is not True:
            raise RepairError("Explicit switch repair confirmation required")
        async with self._owned() as (owner, outcome):
            evidence = await self._evidence()
            if await self._describe(evidence) != preview:
                raise RepairError("Switch or recovery evidence changed")
            incident, original, retired, checkpoint, legacy = evidence
            switch = None if self.startup.power is None else self.startup.power.switch
            if action == "use_new_switch":
                if not preview.can_use_switch:
                    raise RepairError("New switch ON not authorized")
            elif action != "power_restored_manually":
                raise RepairError("Invalid switch repair action")
            async def verify(repair_owner):
                if (repair_owner is not owner or owner is not self.manager.repair_owner
                        or await self.verify_controller(owner) is not True):
                    return False
                if await self.repair._read(owner, ZONE_PRESENCE) & self.repair.mask != self.repair.mask:
                    return False
                if await self.repair._read(owner, SYSTEM_MODE) & MODE_MASK not in (0, 1, 3, 4):
                    return False
                if action == "use_new_switch":
                    if (getattr(switch, "entity_id", None) != preview.new_switch
                            or await switch.state() != "on"):
                        return False
                return True
            engine = SwitchRepair(self.manager, self.incidents, self.journal,
                                  switch, verify, requalify=True)
            await engine.resolve(incident, owner=owner, action=action, confirmed=True,
                approved_switch=preview.new_switch if action == "use_new_switch" else None)
            if await self.journal.raw_marker() != self._replacement():
                raise RepairError("Electrical retirement unconfirmed")
            if (await self.startup.checkpoints.raw_checkpoint() != checkpoint
                    or await self.startup.legacy.load() != legacy):
                raise RepairError("Settings obligations changed")
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.observe_switch(now, "unknown")
                guard.hold_incoherence(now)
            result = await self.incidents.finish_switch_repair(incident,
                checkpoint=checkpoint, legacy=legacy, verified=True)
            outcome["resolved"] = True
        return result
