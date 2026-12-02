"""Persist approved settings before executing restricted register repair."""
import asyncio

from .repair_settings import RepairError


class DurableSettingsRepair:
    """Internal adapter; journal reconciliation and incident closure are external."""

    def __init__(self, store, repair):
        self.store = store
        self.repair = repair
        self.lock = asyncio.Lock()

    async def restore(self, incident, *, owner, mode, settings=None):
        async with self.lock:
            if owner is None or owner is not self.repair.manager.repair_owner:
                raise RepairError("Exclusive repair authorization required")
            if incident.reason != "invalid_settings":
                raise RepairError("Settings incident required")
            if await self.store.current_incident() != incident:
                raise RepairError("Stale intervention")
            if type(mode) is not int or mode not in (1, 3, 4):
                raise RepairError("Unsupported repair mode")
            if settings is not None:
                await self.store.archive(incident)
                await self.store.prepare_settings(
                    incident, settings, mode=mode, zones=self.repair.zones)
            prepared = await self.store.prepared_settings(incident)
            if prepared is None:
                raise RepairError("No approved settings saved")
            saved_mode, saved_settings = prepared
            if saved_mode != mode:
                raise RepairError("Approved operating mode changed")
            if await self.store.current_incident() != incident:
                raise RepairError("Stale intervention")
            if owner is not self.repair.manager.repair_owner:
                raise RepairError("Repair authorization revoked")
            result = await self.repair.restore(saved_settings, owner=owner, mode=saved_mode)
            if result is not True:
                raise RepairError("Settings restoration unconfirmed")
            return True
