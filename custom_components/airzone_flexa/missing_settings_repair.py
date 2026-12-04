"""Explicit recovery of missing settings journals, with durable user approval.

Only absent checkpoint/restoration files may be recreated here. Never infer
power obligations, replace a corrupt file, discard a surviving obligation or
clear another incident. The runtime must serialize all journal mutations.
"""
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass

from .verified_store import MissingJournalError
from .repair_settings import RepairError, SettingsRepair
from .durable_settings_repair import DurableSettingsRepair
from .registers import ENABLED_MASK, NIGHT_MASK


@dataclass(frozen=True)
class MissingSettingsPreview:
    incident_id: str
    missing: tuple[str, ...]
    mode: int
    settings: tuple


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

    async def _missing(self):
        await self.startup.inventory.validate_manifest()
        if not await self._power_confirmed():
            raise RepairError("Electrical safety not confirmed")
        missing = []
        for name, (store, empty) in self.stores.items():
            try:
                payload = await store.async_load()
            except MissingJournalError:
                missing.append(name)
            else:
                if payload != empty:
                    raise RepairError(f"Surviving settings obligation: {name}")
        return tuple(missing)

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
            return None, ()
        evidence = active["evidence"]
        missing = evidence.get("missing")
        if (active["reason"] != "invalid_settings"
                or evidence.get("kind") != "missing_settings"
                or not isinstance(missing, list) or not missing
                or missing != [name for name in self.stores if name in missing]
                or (incident_id is not None and active["incident_id"] != incident_id)):
            raise RepairError("Separate or stale intervention")
        incident = await self.incidents.current_incident()
        if incident is None or incident.incident_id != active["incident_id"]:
            raise RepairError("Intervention changed")
        return incident, tuple(missing)

    async def preview(self, *, mode):
        """Present live candidate values; never write registers or recreate files."""
        async with self._owned() as (owner, _):
            missing = await self._missing()
            incident, original_missing = await self._incident()
            if incident is None:
                if not missing:
                    raise RepairError("No missing settings journal")
                live = await self.repair.read_live(owner=owner, mode=mode)
                incident = await self.incidents.open("invalid_settings",
                    {"kind": "missing_settings", "missing": list(missing)})
                original_missing = missing
            else:
                prepared = await self.incidents.prepared_settings(incident)
                if prepared is not None:
                    # An interrupted repair must resume the original approval.
                    saved_mode, live = prepared
                    if saved_mode != mode or not set(missing) <= set(original_missing):
                        raise RepairError("Repair evidence changed")
                else:
                    if missing != original_missing:
                        raise RepairError("Repair evidence changed")
                    live = await self.repair.read_live(owner=owner, mode=mode)
            return MissingSettingsPreview(incident.incident_id, original_missing, mode, live)

    async def apply(self, incident_id, *, mode, settings=None, confirmed=False):
        """Save explicit approval, apply final settings, recreate only missing files."""
        if confirmed is not True:
            raise RepairError("Explicit user confirmation required")
        async with self._owned() as (owner, outcome):
            incident, original_missing = await self._incident(incident_id)
            if incident is None:
                raise RepairError("Stale intervention")
            missing = await self._missing()
            prepared = await self.incidents.prepared_settings(incident)
            if prepared is None:
                if settings is None or missing != original_missing:
                    raise RepairError("Approval or evidence missing")
                # Revalidate live limits and mode before accepting a new plan.
                settings = tuple(settings)
                await self.repair._validate(owner, settings, mode)
            else:
                if (mode != prepared[0] or settings is not None
                        or not set(missing) <= set(original_missing)):
                    raise RepairError("Resume the saved approval without changes")
            await self.durable.restore(incident, owner=owner, mode=mode, settings=settings)
            prepared = await self.incidents.prepared_settings(incident)
            if prepared is None or prepared[0] != mode:
                raise RepairError("Saved approval missing")
            missing = await self._missing()
            if not set(missing) <= set(original_missing):
                raise RepairError("Additional journal disappeared")
            for name in missing:
                store, empty = self.stores[name]
                await store.create_missing(empty)
            await self.startup.inventory.validate()
            if await self._missing():
                raise RepairError("Settings journals still missing")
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
        # Keep startup suspended until the ordinary startup coordinator has
        # re-read every journal. Do not remove unrelated health suspension.
        return await self.startup.retry()
