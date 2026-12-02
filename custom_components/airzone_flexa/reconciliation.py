"""Read-only inventory of durable recovery obligations before repair or startup."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Obligations:
    power_pending: bool
    checkpoint: object
    legacy: object
    incident: object

    @property
    def clear(self):
        return (not self.power_pending and self.checkpoint is None
                and self.legacy is None and self.incident is None)

    @property
    def next_action(self):
        if self.power_pending:
            return "restore_power"
        if self.incident is not None:
            return "resolve_incident"
        if self.checkpoint is not None and self.legacy is not None:
            return "conflicting_settings"
        if self.checkpoint is not None:
            if self.checkpoint.switch_id is None and self.checkpoint.stage in ("prepared", "power_started"):
                return "await_manual_confirmation"
            return "resume_checkpoint"
        if self.legacy is not None:
            return "restore_legacy"
        return "normal"


class ReconciliationError(Exception):
    pass


class RecoveryInventory:
    """Caller holds exclusive maintenance and serializes all journal mutations."""

    def __init__(self, manager, power, checkpoints, legacy, incidents):
        self.manager = manager
        self.power = power
        self.checkpoints = checkpoints
        self.legacy = legacy
        self.incidents = incidents

    async def inspect(self, *, owner):
        if owner is None or owner is not self.manager.maintenance_owner:
            raise ReconciliationError("Exclusive maintenance required")
        # Read electrical obligations first; never interpret an unreadable journal as empty.
        pending = await self.power.pending()
        if type(pending) is not bool:
            raise ReconciliationError("Invalid power obligation")
        checkpoint = await self.checkpoints.load()
        legacy = await self.legacy.load()
        incident = await self.incidents.current_incident()
        if owner is not self.manager.maintenance_owner:
            raise ReconciliationError("Maintenance authorization revoked")
        return Obligations(pending, checkpoint, legacy, incident)

    async def require_clear(self, *, owner):
        obligations = await self.inspect(owner=owner)
        if not obligations.clear:
            raise ReconciliationError(f"Unresolved obligation: {obligations.next_action}")
        return True
