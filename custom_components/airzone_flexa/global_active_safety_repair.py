"""Restore the electrical and inventory holds before resuming active repair.

This subprocedure never writes a Flexa register or commands a switch. It
archives fresh loss/corruption independently of the paused settings operation,
keeps the original repair intent and permits only conservative safety targets.
"""
from dataclasses import dataclass

from .global_late_peer_repair import GlobalLatePeerRepair
from .global_journal_reconstruction import _same_payload
from .repair_settings import RepairError


SAFETY_PEERS = ("inventory", "power")


@dataclass(frozen=True)
class ActiveSafetyPreview:
    recovery_id: str
    intent_token: str
    token: str
    revision: int
    settings_revision: int
    pending: bool
    names: tuple[str, ...]
    remaining: tuple[str, ...]
    power: object


class GlobalActiveSafetyRepair(GlobalLatePeerRepair):
    async def _safety_context(self, owner):
        record = await self.record.load(allow_peer_repair=True)
        if (record is None or "peer_repair" not in record
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Active global peer repair required")
        active = record["peer_repair"]
        pending = active.get("safety_repair")
        choices = self._choices(record)
        diagnosis = await self._inspect_owned()
        observations = {j.name: j for j in diagnosis.journals}
        if pending is None:
            names = tuple(name for name in SAFETY_PEERS
                          if observations[name].status in ("missing", "malformed"))
            if not names:
                raise RepairError("No newly damaged safety peer")
        else:
            names = tuple(pending["names"])
            original = {j["name"]: j for j in pending["evidence"]}
            for name, observed in observations.items():
                if name not in names and observed.digest != original[name]["digest"]:
                    raise RepairError("Other peer changed during safety repair: " + name)
        # All other peers must still match the active durable plan. A
        # readable pending ON or changed switch cannot be bypassed here.
        self._actions(record, diagnosis, choices, roll_forward="advance" in active,
                      ignore_safety=names)
        remaining = []
        for name in names:
            observed = observations[name]
            if len(choices[name]) != 1:
                raise RepairError("Ambiguous safety repair target")
            if observed.status in ("missing", "malformed"):
                if pending is not None and (observed.digest != original[name]["digest"]
                                            or observed.status != original[name]["status"]):
                    raise RepairError("New safety damage during repair")
                remaining.append(name)
            elif (pending is None or observed.raw is None or not _same_payload(
                    self.record.inspector.stores[name]._decode(observed.raw), choices[name][0])):
                raise RepairError("Unexpected safety peer payload")
        power = observations["power"]
        physical = await self._physical(owner, record, power)
        if await self._inspect_owned() != diagnosis or await self.record.load(
                allow_peer_repair=True) != record:
            raise RepairError("Safety repair evidence changed")
        return record, diagnosis, choices, ActiveSafetyPreview(
            record["recovery_id"], active["token"], diagnosis.token,
            len(active.get("safety_repairs", [])), record.get("settings_revision", 0),
            pending is not None, names, tuple(remaining), physical)

    async def safety_preview(self):
        async with self._owned() as (owner, _):
            return (await self._safety_context(owner))[-1]

    async def repair_safety(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, ActiveSafetyPreview):
            raise RepairError("Explicit safety repair confirmation required")
        async with self._owned() as (owner, _):
            record, diagnosis, choices, current = await self._safety_context(owner)
            if current != preview:
                raise RepairError("Safety repair preview changed")
            if not current.pending:
                record = await self.record.begin_safety_repair(record, diagnosis, current.names)
            for name in SAFETY_PEERS:
                latest, diagnosis, choices, current = await self._safety_context(owner)
                if latest != record:
                    raise RepairError("Safety repair intent changed")
                if name not in current.remaining:
                    continue
                store = self.record.inspector.stores[name]
                async with store.lock:
                    observed = await self._observe_locked(name, store)
                    expected = next(j for j in diagnosis.journals if j.name == name)
                    if observed != expected:
                        raise RepairError("Safety peer evidence changed")
                    await store._save_payload(choices[name][0])
            latest, diagnosis, _, current = await self._safety_context(owner)
            if latest != record or current.remaining:
                raise RepairError("Safety repair incomplete")
            await self.record.finish_safety_repair(record, {
                j.name: j.digest for j in diagnosis.journals if j.name in current.names})
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
        return "global_recovery"
