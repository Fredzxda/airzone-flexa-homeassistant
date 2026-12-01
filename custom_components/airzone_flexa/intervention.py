"""Explicit resolution of a blocked recovery, independent of UI."""
import asyncio
from dataclasses import dataclass
from .restoration import ZoneSettings, plan


@dataclass(frozen=True)
class Intervention:
    reason: str
    incident_id: str


class InterventionResolver:
    """Adapters must archive evidence and verify live state before clearing obligations."""
    def __init__(self, manager, backend):
        self.manager = manager
        self.backend = backend
        self.lock = asyncio.Lock()

    async def resolve(self, incident_id, action, *, confirmed=False, settings=None):
        if not confirmed:
            raise ValueError("Explicit confirmation required")
        if self.lock.locked():
            raise RuntimeError("Repair already active")
        async with self.lock:
            return await self._resolve(incident_id, action, settings)

    async def _resolve(self, incident_id, action, settings):
        incident = await self.backend.current_incident()
        if incident is None or incident.incident_id != incident_id:
            raise ValueError("Stale intervention")
        allowed = {"switch_changed": ("use_new_switch", "power_restored_manually"),
                   "invalid_settings": ("retry", "correct", "abandon")}
        if action not in allowed.get(incident.reason, ()):
            raise ValueError("Invalid repair action")
        if action == "correct":
            settings = tuple(settings or ())
            plan(settings)
        elif settings is not None:
            raise ValueError("Unexpected replacement settings")
        previously_blocked = "maintenance" in self.manager.suspension_reasons
        owner = self.manager.begin_repair()
        resolved = False
        touched = False
        try:
            await self.manager.drain()
            current = await self.backend.current_incident()
            if current != incident:
                raise ValueError("Stale intervention")
            touched = True
            if incident.reason == "switch_changed":
                if action not in ("use_new_switch", "power_restored_manually"):
                    raise ValueError("Invalid power resolution")
                await self.backend.archive(incident)
                # Backend must validate selected switch identity and authorization.
                await self.backend.resolve_power(action, owner)
            elif incident.reason == "invalid_settings":
                if action not in ("retry", "correct", "abandon"):
                    raise ValueError("Invalid settings resolution")
                if action == "correct":
                    settings = tuple(settings or ())
                    plan(settings)
                await self.backend.archive(incident)
                if action == "abandon":
                    await self.backend.accept_live_settings(owner)
                else:
                    await self.backend.restore_settings(owner, settings)
            else:
                raise ValueError("Unknown intervention")
            # Backend must verify both journals and live registers.
            resolved = await self.backend.verify_resolved(owner)
            if resolved:
                self.manager.resume(reason="intervention")
            return resolved
        finally:
            self.manager.end_maintenance(owner, resolved=resolved or not touched and not previously_blocked)


def operating_state(manager, *, critical=False, degraded=False):
    if critical:
        return "critical"
    if manager.maintenance_owner is not None:
        return "maintenance"
    if manager.suspension_reasons & {"startup", "intervention", "maintenance", "manual"}:
        return "intervention_required"
    if degraded or manager.suspended:
        return "degraded"
    return "normal"
