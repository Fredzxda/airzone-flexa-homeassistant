"""Shared exclusive startup repair session and electrical guard."""
from contextlib import asynccontextmanager, nullcontext
from .repair_settings import RepairError, SettingsRepair
from .durable_settings_repair import DurableSettingsRepair
from .registers import SYSTEM_MODE, MODE_MASK, ENABLED_MASK, NIGHT_MASK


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

    async def _preview_mode(self, owner, mode):
        if mode is None:
            if not await self._power_confirmed():
                raise RepairError("Electrical safety not confirmed")
            mode = await self.repair._read(owner, SYSTEM_MODE) & MODE_MASK
        return mode

    async def _check_preview(self, owner, incident, mode, prepared, expected):
        if expected is None:
            return
        if expected.incident_id != incident.incident_id or expected.mode != mode:
            raise RepairError("Stale settings preview")
        if expected.electrical_revision != await self.incidents.electrical_revision():
            raise RepairError("Electrical intervention changed since preview")
        approval = None if prepared is None else prepared[1]
        if approval != expected.approved:
            raise RepairError("Saved approval changed")
        if prepared is None:
            live = await self.repair.read_live(owner=owner, mode=mode)
            shown = expected.live if hasattr(expected, "live") else expected.settings
            def relevant(z):
                return (z.zone, z.minimum, z.maximum, z.target,
                        z.state & (ENABLED_MASK | NIGHT_MASK))
            if tuple(map(relevant, live)) != tuple(map(relevant, shown)):
                raise RepairError("Live settings changed since preview")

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

