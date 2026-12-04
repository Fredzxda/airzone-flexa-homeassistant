"""Shared exclusive startup repair session and electrical guard."""
from contextlib import asynccontextmanager, nullcontext
from .repair_settings import RepairError, SettingsRepair
from .durable_settings_repair import DurableSettingsRepair


class SettingsRepairSession:
    def __init__(self, startup, zones, verify_power):
        if startup.inventory is None:
            raise ValueError("Strict journal inventory required")
        self.startup = startup
        self.manager = startup.manager
        self.incidents = startup.incidents
        self.verify_power = verify_power
        self.repair = SettingsRepair(self.manager, zones, self._power_confirmed)
        self.durable = DurableSettingsRepair(self.incidents, self.repair)

    async def _power_confirmed(self):
        marker = await self.startup.journal.raw_marker()
        return (marker is not None and marker["pending"] is False
                and marker["switch_id"] == self.startup.journal.switch_id
                and await self.verify_power() is True)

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

