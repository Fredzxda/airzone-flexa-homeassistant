"""Repair newly lost peers without resetting the globally verified phase.

Only deterministic baselines or completed retirement targets are eligible.
A lost peer with two possible retirement states is deliberately not guessed.
Every new damaged byte snapshot is archived before verified atomic writes.
"""
from dataclasses import dataclass

from .global_obligation_retirement import GlobalObligationRetirement
from .global_journal_reconstruction import _same_payload
from .global_recovery_record import PEER_REPAIR_PHASES
from .global_recovery_diagnosis import GlobalRecoveryDiagnosis, diagnosis_token
from .repair_settings import RepairError


@dataclass(frozen=True)
class LatePeerPreview:
    recovery_id: str
    phase: str
    revision: int
    token: str
    active: bool
    actions: tuple[tuple[str, str], ...]
    power: object


class GlobalLatePeerRepair(GlobalObligationRetirement):
    async def _inspect_owned(self):
        inspector = self.record.inspector
        observations = []
        for name, store in inspector.stores.items():
            async with store.lock:
                observations.append(await self._observe_locked(name, store))
        if any(j.status in ("inaccessible", "oversized") for j in observations):
            raise RepairError("Late peer evidence inaccessible or oversized")
        return GlobalRecoveryDiagnosis(tuple(observations),
            diagnosis_token(inspector.scope(), observations))

    def _choices(self, record):
        _, baseline = self._baseline(record)
        phase = record.get("retirement_resume_phase", record["phase"])
        if phase in ("retiring", "obligations_reconciled"):
            _, _, retired, _, retained, _ = self._retirement_plan(record)
            if retained:
                raise RepairError("Separate unresolved incident")
            if phase == "obligations_reconciled":
                return {name: (retired.get(name, value),) for name, value in baseline.items()}
            return {name: (value, retired[name]) if name in retired and not
                    _same_payload(value, retired[name]) else (value,)
                    for name, value in baseline.items()}
        return {name: (value,) for name, value in baseline.items()}

    def _actions(self, record, diagnosis, choices):
        active = record.get("peer_repair")
        original = {} if active is None else {j["name"]: j for j in active["evidence"]}
        actions = []
        for observed in diagnosis.journals:
            name = observed.name
            store = self.record.inspector.stores[name]
            allowed = choices[name]
            damaged = observed.status in ("missing", "malformed")
            if active is not None:
                old = original[name]
                was_damaged = old["status"] in ("missing", "malformed")
                if not was_damaged:
                    if observed.digest != old["digest"]:
                        raise RepairError("Unplanned peer change: " + name)
                elif damaged and (observed.digest != old["digest"]
                                   or observed.status != old["status"]):
                    raise RepairError("New damage during peer repair: " + name)
            if damaged:
                if len(allowed) != 1:
                    raise RepairError("Ambiguous partially retired peer: " + name)
                actions.append((name, "repair"))
                continue
            # Marked inventory is deliberately classified incompatible by the
            # ordinary inspector. Accept it only as the exact known payload.
            payload = store._decode(observed.raw)
            if not any(_same_payload(payload, value) for value in allowed):
                raise RepairError("Divergent readable peer: " + name)
            actions.append((name, "done" if active is not None and
                            original[name]["status"] in ("missing", "malformed") else "preserve"))
        return tuple(actions)

    async def _context_late(self, owner):
        record = await self.record.load(allow_peer_repair=True)
        if (record is None or record["phase"] not in PEER_REPAIR_PHASES
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Reconstructed global scope required")
        choices = self._choices(record)
        diagnosis = await self._inspect_owned()
        actions = self._actions(record, diagnosis, choices)
        if "peer_repair" not in record and not any(a == "repair" for _, a in actions):
            raise RepairError("No newly damaged peer")
        power = next(j for j in diagnosis.journals if j.name == "power")
        physical = await self._physical(owner, record, power)
        if await self._inspect_owned() != diagnosis or await self.record.load(
                allow_peer_repair=True) != record:
            raise RepairError("Late peer evidence changed")
        return record, diagnosis, choices, LatePeerPreview(record["recovery_id"],
            record["phase"], len(record.get("peer_repair_history", [])), diagnosis.token,
            "peer_repair" in record, actions, physical)

    async def preview(self):
        async with self._owned() as (owner, _):
            return (await self._context_late(owner))[-1]

    async def repair_peers(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, LatePeerPreview):
            raise RepairError("Explicit late peer repair confirmation required")
        async with self._owned() as (owner, _):
            record, diagnosis, choices, current = await self._context_late(owner)
            if current != preview:
                raise RepairError("Late peer repair preview changed")
            if "peer_repair" not in record:
                record = await self.record.begin_peer_repair(record, diagnosis)
            # Restore the manifest hold first, then the electrical marker.
            for name, store in self.record.inspector.stores.items():
                diagnosis = await self._inspect_owned()
                actions = dict(self._actions(record, diagnosis, choices))
                power = next(j for j in diagnosis.journals if j.name == "power")
                await self._physical(owner, record, power)
                if await self.record.load(allow_peer_repair=True) != record:
                    raise RepairError("Late peer repair record changed")
                if actions[name] != "repair":
                    continue
                async with store.lock:
                    observed = await self._observe_locked(name, store)
                    expected = next(j for j in diagnosis.journals if j.name == name)
                    if observed != expected:
                        raise RepairError("Late peer damage changed")
                    await store._save_payload(choices[name][0])
            diagnosis = await self._inspect_owned()
            if any(a == "repair" for _, a in self._actions(record, diagnosis, choices)):
                raise RepairError("Late peer repair incomplete")
            power = next(j for j in diagnosis.journals if j.name == "power")
            await self._physical(owner, record, power)
            if await self._inspect_owned() != diagnosis:
                raise RepairError("Late peer evidence changed after verification")
            damaged = {j["name"] for j in record["peer_repair"]["evidence"]
                       if j["status"] in ("missing", "malformed")}
            await self.record.finish_peer_repair(record,
                {j.name: j.digest for j in diagnosis.journals if j.name in damaged})
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
        return "global_recovery"
