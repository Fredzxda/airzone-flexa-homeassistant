"""Explicit power-only repair; never issue a power-off command."""
import asyncio
from .power import PowerError


class SwitchRepair:
    def __init__(self, manager, incidents, journal, switch, verify_controller, *, timeout=15):
        self.manager = manager
        self.incidents = incidents
        self.journal = journal
        self.switch = switch
        self.verify_controller = verify_controller
        self.timeout = timeout
        self.lock = asyncio.Lock()

    async def resolve(self, incident, *, owner, action, confirmed=False, approved_switch=None):
        async with self.lock:
            if confirmed is not True or owner is None or owner is not self.manager.repair_owner:
                raise PowerError("Explicit exclusive repair required")
            if incident.reason != "switch_changed" or await self.incidents.current_incident() != incident:
                raise PowerError("Stale switch incident")
            marker = await self.journal.raw_marker()
            if marker is None or marker["pending"] is not True or marker["switch_id"] == self.journal.switch_id:
                raise PowerError("No mismatched pending power marker")
            if action == "use_new_switch":
                if (self.switch is None or approved_switch != self.journal.switch_id
                        or self.switch.entity_id != approved_switch):
                    raise PowerError("New switch identity not approved")
            elif action != "power_restored_manually" or approved_switch is not None:
                raise PowerError("Invalid power repair action")
            await self.incidents.archive(incident)
            await self.incidents.archive_power(incident, marker)
            if (owner is not self.manager.repair_owner
                    or await self.incidents.current_incident() != incident
                    or await self.journal.raw_marker() != marker):
                raise PowerError("Power repair authorization changed")
            async with asyncio.timeout(self.timeout):
                if action == "use_new_switch":
                    if await self.switch.state() != "on":
                        await self.switch.set_power(True)
                    if await self.switch.state() != "on":
                        raise PowerError("New switch not confirmed on")
                if await self.verify_controller(owner) is not True:
                    raise PowerError("Controller power or identity unconfirmed")
            if (owner is not self.manager.repair_owner
                    or await self.incidents.current_incident() != incident):
                raise PowerError("Power repair authorization changed")
            await self.journal.retire_mismatch(expected=marker, verified=True)
            return True
