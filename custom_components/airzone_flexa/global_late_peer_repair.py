"""Repair newly lost peers without resetting the globally verified phase.

Only deterministic baselines or completed retirement targets are eligible.
During retiring, an explicit roll-forward may finish the already authorized
retirement rather than guess a lost peer's last state. Every new damaged byte
snapshot is archived before verified atomic writes.
"""
from dataclasses import dataclass

from .global_obligation_retirement import GlobalObligationRetirement
from .global_journal_reconstruction import _same_payload
from .global_recovery_record import PEER_REPAIR_PHASES, DAMAGE_PEERS, active_peer_preimages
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
    roll_forward: bool = False
    settings_revision: int = 0
    safety_revision: int = 0
    damage_revision: int = 0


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

    def _actions(self, record, diagnosis, choices, *, roll_forward=False,
                 ignore_safety=(), ignore_damage=()):
        active = record.get("peer_repair")
        original = {} if active is None else active_peer_preimages(active)
        actions = []
        advance = () if active is None else active.get("advance", ())
        for observed in diagnosis.journals:
            name = observed.name
            if name in ignore_safety:
                if name not in ("inventory", "power"):
                    raise RepairError("Invalid safety repair scope")
                continue
            if name in ignore_damage:
                if name not in DAMAGE_PEERS:
                    raise RepairError("Invalid additional damage scope")
                continue
            store = self.record.inspector.stores[name]
            allowed = choices[name]
            damaged = observed.status in ("missing", "malformed")
            planned = active is not None and (
                original[name]["status"] in ("missing", "malformed") or name in advance)
            # The original intent stays immutable; a completed supplemental
            # safety repair provides the new, exact digest for that peer.
            repaired_digest = next((receipt["results"][name] for receipt in
                reversed(active.get("safety_repairs", [])) if name in receipt["results"]),
                None) if active is not None else None
            if repaired_digest is not None:
                if (observed.digest != repaired_digest or damaged
                        or len(allowed) != 1
                        or not _same_payload(store._decode(observed.raw), allowed[0])):
                    raise RepairError("Safety peer changed after repair: " + name)
                actions.append((name, "done" if planned else "preserve"))
                continue
            if active is not None:
                old = original[name]
                was_damaged = old["status"] in ("missing", "malformed")
                if not planned and observed.digest != old["digest"]:
                    raise RepairError("Unplanned peer change: " + name)
                if damaged and (not was_damaged or observed.digest != old["digest"]
                                or observed.status != old["status"]):
                    raise RepairError("New damage during peer repair: " + name)
            if damaged:
                if len(allowed) != 1 and not roll_forward:
                    raise RepairError("Ambiguous partially retired peer: " + name)
                actions.append((name, "repair"))
                continue
            # Marked inventory is deliberately classified incompatible by the
            # ordinary inspector. Accept it only as the exact known payload.
            payload = store._decode(observed.raw)
            if not any(_same_payload(payload, value) for value in allowed):
                raise RepairError("Divergent readable peer: " + name)
            if planned:
                if _same_payload(payload, allowed[-1] if roll_forward else allowed[0]):
                    action = "done"
                elif (roll_forward and name in advance and observed.digest == original[name]["digest"]):
                    action = "advance"
                else:
                    raise RepairError("Unexpected repaired payload: " + name)
            elif roll_forward and len(allowed) > 1 and not _same_payload(payload, allowed[-1]):
                if active is not None:
                    raise RepairError("Unplanned retirement continuation: " + name)
                action = "advance"
            else:
                action = "preserve"
            actions.append((name, action))
        return tuple(actions)

    async def _verify_roll_forward(self, owner, record):
        # The existing retiring intent covers the same original incidents.
        # Fresh full live verification is required before continuing it.
        mode, approved = self.startup.incidents._decode_repair(record["settings_approval"])
        live = await self.repair.read_live(owner=owner, mode=mode)
        if self._relevant(live) != self._relevant(approved):
            raise RepairError("Retirement settings no longer match approval")

    async def _context_late(self, owner, *, roll_forward=False):
        record = await self.record.load(allow_peer_repair=True)
        if (record is None or record["phase"] not in PEER_REPAIR_PHASES
                or record["scope"] != self.record.inspector.scope()):
            raise RepairError("Reconstructed global scope required")
        if "safety_repair" in record.get("peer_repair", {}):
            raise RepairError("Complete active safety repair first")
        if record.get("peer_settings_recheck"):
            raise RepairError("Complete active peer settings recheck first")
        if "peer_repair" in record:
            roll_forward = "advance" in record["peer_repair"]
        if roll_forward and record["phase"] != "retiring":
            raise RepairError("Roll-forward requires an existing retirement intent")
        choices = self._choices(record)
        diagnosis = await self._inspect_owned()
        actions = self._actions(record, diagnosis, choices, roll_forward=roll_forward)
        if "peer_repair" not in record and not any(a == "repair" for _, a in actions):
            raise RepairError("No newly damaged peer")
        power = next(j for j in diagnosis.journals if j.name == "power")
        physical = await self._physical(owner, record, power)
        if roll_forward:
            await self._verify_roll_forward(owner, record)
        if await self._inspect_owned() != diagnosis or await self.record.load(
                allow_peer_repair=True) != record:
            raise RepairError("Late peer evidence changed")
        return record, diagnosis, choices, LatePeerPreview(record["recovery_id"],
            record["phase"], len(record.get("peer_repair_history", [])), diagnosis.token,
            "peer_repair" in record, actions, physical, roll_forward,
            record.get("settings_revision", 0),
            len(record.get("peer_repair", {}).get("safety_repairs", [])),
            len(record.get("peer_repair", {}).get("damage_revisions", [])))

    async def preview(self, *, roll_forward=False):
        async with self._owned() as (owner, _):
            return (await self._context_late(owner, roll_forward=roll_forward))[-1]

    async def repair_peers(self, preview, *, confirmed=False):
        if confirmed is not True or not isinstance(preview, LatePeerPreview):
            raise RepairError("Explicit late peer repair confirmation required")
        async with self._owned() as (owner, _):
            record, diagnosis, choices, current = await self._context_late(
                owner, roll_forward=preview.roll_forward)
            if current != preview:
                raise RepairError("Late peer repair preview changed")
            if "peer_repair" not in record:
                advance = ([name for name, action in current.actions if action == "advance"]
                           if current.roll_forward else None)
                record = await self.record.begin_peer_repair(record, diagnosis, advance=advance)
            # Preserve the ordinary repair order; continuation must archive
            # incident resolution before removing either settings snapshot.
            stores = self.record.inspector.stores
            order = (("inventory", "power", "incidents", "restoration", "checkpoint")
                     if current.roll_forward else tuple(stores))
            for name in order:
                store = stores[name]
                diagnosis = await self._inspect_owned()
                actions = dict(self._actions(record, diagnosis, choices,
                                             roll_forward=current.roll_forward))
                power = next(j for j in diagnosis.journals if j.name == "power")
                await self._physical(owner, record, power)
                if current.roll_forward:
                    await self._verify_roll_forward(owner, record)
                if await self.record.load(allow_peer_repair=True) != record:
                    raise RepairError("Late peer repair record changed")
                if actions[name] not in ("repair", "advance"):
                    continue
                async with store.lock:
                    observed = await self._observe_locked(name, store)
                    expected = next(j for j in diagnosis.journals if j.name == name)
                    if observed != expected:
                        raise RepairError("Late peer damage changed")
                    await store._save_payload(choices[name][-1] if current.roll_forward
                                              else choices[name][0])
            diagnosis = await self._inspect_owned()
            if any(a in ("repair", "advance") for _, a in self._actions(
                    record, diagnosis, choices, roll_forward=current.roll_forward)):
                raise RepairError("Late peer repair incomplete")
            power = next(j for j in diagnosis.journals if j.name == "power")
            await self._physical(owner, record, power)
            if current.roll_forward:
                await self._verify_roll_forward(owner, record)
            if await self._inspect_owned() != diagnosis:
                raise RepairError("Late peer evidence changed after verification")
            damaged = {j["name"] for j in record["peer_repair"]["evidence"]
                       if j["status"] in ("missing", "malformed")}
            damaged.update(record["peer_repair"].get("advance", []))
            for revision in record["peer_repair"].get("damage_revisions", []):
                damaged.update(revision["names"])
            await self.record.finish_peer_repair(record,
                {j.name: j.digest for j in diagnosis.journals if j.name in damaged})
            guard = None if self.startup.power is None else self.startup.power.switch_health
            if guard is not None:
                now = self.startup.power.clock()
                guard.invalidate(now)
                guard.hold_incoherence(now)
        return "global_recovery"
