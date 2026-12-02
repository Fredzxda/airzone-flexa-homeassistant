"""Retire obsolete checkpoints only after archived, verified settings repair."""
from .repair_settings import RepairError
from .registers import ENABLED_MASK, NIGHT_MASK


class CheckpointRetirement:
    def __init__(self, incidents, checkpoints, power, legacy, repair):
        self.incidents = incidents
        self.checkpoints = checkpoints
        self.power = power
        self.legacy = legacy
        self.repair = repair

    async def retire(self, incident, *, owner):
        if owner is None or owner is not self.repair.manager.repair_owner:
            raise RepairError("Exclusive repair authorization required")
        if incident.reason != "invalid_settings" or await self.incidents.current_incident() != incident:
            raise RepairError("Stale settings incident")
        if await self.power.pending() is not False or await self.legacy.load() is not None:
            raise RepairError("Other recovery obligations remain")
        prepared = await self.incidents.prepared_settings(incident)
        if prepared is None:
            raise RepairError("No approved settings")
        mode, settings = prepared
        raw = await self.checkpoints.raw_checkpoint()
        await self.incidents.archive(incident)
        if raw is not None:
            await self.incidents.archive_checkpoint(incident, raw)
        live = await self.repair.read_live(owner=owner, mode=mode)
        def relevant(z):
            return (z.zone, z.minimum, z.maximum, z.target, z.state & (ENABLED_MASK | NIGHT_MASK))
        if sorted(map(relevant, live)) != sorted(map(relevant, settings)):
            raise RepairError("Live settings differ from approved repair")
        if (owner is not self.repair.manager.repair_owner
                or await self.incidents.current_incident() != incident
                or await self.incidents.prepared_settings(incident) != prepared
                or await self.power.pending() is not False
                or await self.legacy.load() is not None):
            raise RepairError("Recovery obligations changed")
        if raw is not None:
            await self.checkpoints.retire_repaired(expected=raw, verified=True)
        if await self.checkpoints.raw_checkpoint() is not None:
            raise RepairError("Checkpoint remains")
        return True
