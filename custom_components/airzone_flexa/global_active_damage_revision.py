"""Extend a paused peer repair with new, explicitly archived non-safety damage.

No journal targets, incident receipts, or approvals are changed by revision.
The original execution order and verification gates still govern every write.
"""
from dataclasses import dataclass

from .global_late_peer_repair import GlobalLatePeerRepair
from .global_recovery_record import DAMAGE_PEERS, active_peer_preimages
from .repair_settings import RepairError


@dataclass(frozen=True)
class ActiveDamagePreview:
    recovery_id: str
    intent_token: str
    token: str
    phase: str
    revision: int
    settings_revision: int
    safety_revision: int
    names: tuple[str, ...]
    safety_damage: tuple[str, ...]
    roll_forward: bool
    power: object


class GlobalActiveDamageRevision(GlobalLatePeerRepair):
    async def _damage_context(self, owner):
        record = await self.record.load(allow_peer_repair=True)
        if (record is None or "peer_repair" not in record
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Active global peer repair required")
        active = record["peer_repair"]
        if "safety_repair" in active:
            raise RepairError("Separate active safety repair requires resolution")
        roll_forward = "advance" in active
        choices = self._choices(record)
        diagnosis = await self._inspect_owned()
        observed = {j.name: j for j in diagnosis.journals}
        original = active_peer_preimages(active)
        names = tuple(name for name in DAMAGE_PEERS
            if observed[name].status in ("missing", "malformed")
            and (observed[name].status, observed[name].digest) != (
                original[name]["status"], original[name]["digest"]))
        if not names:
            raise RepairError("No additional non-safety damage")
        if not roll_forward and any(len(choices[name]) != 1 for name in names):
            raise RepairError("Ambiguous damaged peer requires separate retirement review")
        # A simultaneous safety loss may be archived in this observation,
        # but only the independent safety workflow may repair it.
        safety = tuple(name for name in ("inventory", "power")
                       if observed[name].status in ("missing", "malformed"))
        self._actions(record, diagnosis, choices, roll_forward=roll_forward,
                      ignore_safety=safety, ignore_damage=names)
        physical = await self._physical(owner, record, observed["power"])
        if await self._inspect_owned() != diagnosis or await self.record.load(
                allow_peer_repair=True) != record:
            raise RepairError("Additional damage evidence changed")
        return record, diagnosis, ActiveDamagePreview(
            record["recovery_id"], active["token"], diagnosis.token, record["phase"],
            len(active.get("damage_revisions", [])), record.get("settings_revision", 0),
            len(active.get("safety_repairs", [])), names, safety, roll_forward, physical)

    async def damage_preview(self):
        async with self._owned() as (owner, _):
            return (await self._damage_context(owner))[-1]

    async def revise_damage(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, ActiveDamagePreview):
            raise RepairError("Explicit additional damage confirmation required")
        async with self._owned() as (owner, _):
            record, diagnosis, current = await self._damage_context(owner)
            if current != preview:
                raise RepairError("Additional damage preview changed")
            await self.record.revise_active_damage(record, diagnosis, current.names)
        return "global_recovery"
