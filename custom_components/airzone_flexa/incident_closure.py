"""Close a verified settings incident only after all recovery obligations retire."""
import asyncio
from .repair_settings import RepairError
from .registers import ENABLED_MASK, NIGHT_MASK


class SettingsIncidentClosure:
    def __init__(self, incidents, legacy_retirement, checkpoint_retirement, inventory, repair):
        self.incidents = incidents
        self.legacy_retirement = legacy_retirement
        self.checkpoint_retirement = checkpoint_retirement
        self.inventory = inventory
        self.repair = repair
        self.lock = asyncio.Lock()

    async def close(self, incident, *, owner):
        async with self.lock:
            if owner is None or owner is not self.repair.manager.repair_owner:
                raise RepairError("Exclusive repair authorization required")
            if incident.reason != "invalid_settings" or await self.incidents.current_incident() != incident:
                raise RepairError("Stale settings incident")
            prepared = await self.incidents.prepared_settings(incident)
            if prepared is None:
                raise RepairError("No approved settings")
            mode, settings = prepared
            if await self.legacy_retirement.retire(incident, owner=owner) is not True:
                raise RepairError("Legacy retirement unconfirmed")
            if await self.checkpoint_retirement.retire(incident, owner=owner) is not True:
                raise RepairError("Checkpoint retirement unconfirmed")
            live = await self.repair.read_live(owner=owner, mode=mode)
            def relevant(z):
                return (z.zone, z.minimum, z.maximum, z.target, z.state & (ENABLED_MASK | NIGHT_MASK))
            if sorted(map(relevant, live)) != sorted(map(relevant, settings)):
                raise RepairError("Live settings differ from approved repair")
            obligations = await self.inventory.inspect(owner=owner)
            if (obligations.power_pending or obligations.checkpoint is not None
                    or obligations.legacy is not None or obligations.incident != incident):
                raise RepairError("Recovery obligations remain or incident changed")
            if (owner is not self.repair.manager.repair_owner
                    or await self.incidents.prepared_settings(incident) != prepared):
                raise RepairError("Repair authorization or approval changed")
            await self.incidents.clear(incident, verified=True)
            return True
