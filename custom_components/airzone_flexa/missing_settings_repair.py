"""Repair absent or malformed settings journals with durable approval.

Never infer power obligations or discard surviving obligations.
Runtime must serialize all journal mutations.
"""
import base64
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

from .verified_store import CorruptJournalError, MissingJournalError
from .repair_settings import RepairError, SettingsRepair
from .durable_settings_repair import DurableSettingsRepair
from .registers import ENABLED_MASK, NIGHT_MASK


@dataclass(frozen=True)
class MissingSettingsPreview:
    incident_id: str
    missing: tuple[str, ...]
    mode: int
    settings: tuple
    corrupt: tuple[str, ...] = ()


class MissingSettingsRepair:
    def __init__(self, startup, zones, verify_power):
        if startup.inventory is None:
            raise ValueError("Strict journal inventory required")
        self.startup = startup
        self.manager = startup.manager
        self.incidents = startup.incidents
        self.verify_power = verify_power
        self.repair = SettingsRepair(self.manager, zones, self._power_confirmed)
        self.durable = DurableSettingsRepair(self.incidents, self.repair)
        self.stores = {
            "checkpoint": (startup.checkpoints.store, {"checkpoint": None}),
            "restoration": (startup.legacy.store, {"settings": None}),
        }
        if not all(store.require_existing for store, _ in self.stores.values()):
            raise ValueError("Strict settings journals required")

    async def _power_confirmed(self):
        marker = await self.startup.journal.raw_marker()
        return (marker is not None and marker["pending"] is False
                and marker["switch_id"] == self.startup.journal.switch_id
                and await self.verify_power() is True)

    async def _damage(self):
        await self.startup.inventory.validate_manifest()
        if not await self._power_confirmed():
            raise RepairError("Electrical safety not confirmed")
        damage = {}
        for name, (store, empty) in self.stores.items():
            try:
                payload = await store.async_load()
            except MissingJournalError:
                damage[name] = None
            except CorruptJournalError:
                damage[name] = base64.b64encode(await store.read_corrupt()).decode("ascii")
            else:
                if payload != empty:
                    raise RepairError(f"Surviving settings obligation: {name}")
        return damage

    @asynccontextmanager
    async def _owned(self):
        # Serialize startup/retry and electrical operations. No normal command
        # can enter between startup suspension and exclusive repair ownership.
        power_lock = (nullcontext() if self.startup.power is None
                      else self.startup.power.lock)
        async with self.startup.lock, power_lock:
            reasons = self.manager.suspension_reasons
            if ("startup" not in reasons or reasons - {"startup", "maintenance", "health"}
                    or self.manager.maintenance_owner is not None):
                raise RepairError("Separate intervention or active recovery")
            prior_maintenance = "maintenance" in reasons
            self.manager.suspend(reason="intervention")
            self.manager.resume(reason="startup")
            owner = None
            outcome = {"resolved": False}
            try:
                owner = self.manager.begin_repair()
                await self.manager.drain()
                yield owner, outcome
            finally:
                self.manager.suspend(reason="startup")
                if owner is not None:
                    self.manager.end_maintenance(owner, resolved=outcome["resolved"] or not prior_maintenance)
                self.manager.resume(reason="intervention")

    async def _incident(self, incident_id=None):
        data = await self.incidents.snapshot()
        active = data["active"]
        if active is None:
            if incident_id is not None:
                raise RepairError("Stale intervention")
            return None, {}
        evidence = active["evidence"]
        missing = evidence.get("missing")
        corrupt = evidence.get("corrupt", {})
        if (active["reason"] != "invalid_settings"
                or evidence.get("kind") != "missing_settings"
                or not isinstance(missing, list)
                or not isinstance(corrupt, dict)
                or not (missing or corrupt)
                or missing != [name for name in self.stores if name in missing]
                or set(corrupt) - set(self.stores)
                or set(missing) & set(corrupt)
                or any(not isinstance(value, str) for value in corrupt.values())
                or (incident_id is not None and active["incident_id"] != incident_id)):
            raise RepairError("Separate or stale intervention")
        for value in corrupt.values():
            try:
                raw = base64.b64decode(value, validate=True)
            except ValueError as err:
                raise RepairError("Invalid archived journal bytes") from err
            if len(raw) > 1024 * 1024:
                raise RepairError("Archived journal too large")
        incident = await self.incidents.current_incident()
        if incident is None or incident.incident_id != active["incident_id"]:
            raise RepairError("Intervention changed")
        return incident, {name: None if name in missing else corrupt[name]
                          for name in self.stores if name in missing or name in corrupt}

    @staticmethod
    def _unchanged_subset(current, original):
        return all(name in original and original[name] == value
                   for name, value in current.items())

    async def preview(self, *, mode):
        """Present live candidate values; never write registers or repair files."""
        async with self._owned() as (owner, _):
            damage = await self._damage()
            incident, original_damage = await self._incident()
            if incident is None:
                if not damage:
                    raise RepairError("No missing or corrupt settings journal")
                live = await self.repair.read_live(owner=owner, mode=mode)
                incident = await self.incidents.open("invalid_settings",
                    {"kind": "missing_settings",
                     "missing": [name for name, value in damage.items() if value is None],
                     "corrupt": {name: value for name, value in damage.items() if value is not None}})
                original_damage = damage
            else:
                prepared = await self.incidents.prepared_settings(incident)
                if prepared is not None:
                    saved_mode, live = prepared
                    if saved_mode != mode or not self._unchanged_subset(damage, original_damage):
                        raise RepairError("Repair evidence changed")
                else:
                    if damage != original_damage:
                        raise RepairError("Repair evidence changed")
                    live = await self.repair.read_live(owner=owner, mode=mode)
            return MissingSettingsPreview(incident.incident_id,
                tuple(name for name, value in original_damage.items() if value is None),
                mode, live,
                tuple(name for name, value in original_damage.items() if value is not None))

    async def apply(self, incident_id, *, mode, settings=None, confirmed=False):
        if confirmed is not True:
            raise RepairError("Explicit user confirmation required")
        async with self._owned() as (owner, outcome):
            incident, original_damage = await self._incident(incident_id)
            if incident is None:
                raise RepairError("Stale intervention")
            damage = await self._damage()
            prepared = await self.incidents.prepared_settings(incident)
            if prepared is None:
                if settings is None or damage != original_damage:
                    raise RepairError("Approval or evidence missing")
                settings = tuple(settings)
                await self.repair._validate(owner, settings, mode)
            else:
                if (mode != prepared[0] or settings is not None
                        or not self._unchanged_subset(damage, original_damage)):
                    raise RepairError("Resume the saved approval without changes")
            await self.durable.restore(incident, owner=owner, mode=mode, settings=settings)
            prepared = await self.incidents.prepared_settings(incident)
            if prepared is None or prepared[0] != mode:
                raise RepairError("Saved approval missing")
            damage = await self._damage()
            if not self._unchanged_subset(damage, original_damage):
                raise RepairError("Journal damage changed")
            snapshot = await self.incidents.snapshot()
            active = snapshot["active"]
            if (active is None or active["incident_id"] != incident.incident_id
                    or active not in snapshot["archives"]
                    or (await self._incident(incident_id))[1] != original_damage):
                raise RepairError("Original evidence not durably archived")
            for name, encoded in damage.items():
                store, empty = self.stores[name]
                if encoded is None:
                    await store.create_missing(empty)
                else:
                    await store.replace_corrupt(empty, expected=base64.b64decode(encoded, validate=True))
            await self.startup.inventory.validate()
            if await self._damage():
                raise RepairError("Damaged settings journals remain")
            live = await self.repair.read_live(owner=owner, mode=mode)
            def relevant(z):
                return (z.zone, z.minimum, z.maximum, z.target,
                        z.state & (ENABLED_MASK | NIGHT_MASK))
            if sorted(map(relevant, live)) != sorted(map(relevant, prepared[1])):
                raise RepairError("Live settings differ from approval")
            if (await self.incidents.current_incident() != incident
                    or await self.incidents.prepared_settings(incident) != prepared):
                raise RepairError("Approval changed")
            await self.incidents.clear(incident, verified=True)
            outcome["resolved"] = True
        return await self.startup.retry()
