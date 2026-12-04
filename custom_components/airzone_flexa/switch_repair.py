"""Explicit power-only repair; never issue a power-off command."""
import asyncio
from .power import PowerError


class SwitchRepair:
    def __init__(self, manager, incidents, journal, switch, verify_controller, *, timeout=15, poll_interval=.25, sleep=asyncio.sleep, requalify=False):
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("Invalid confirmation timing")
        self.poll_interval = poll_interval
        self.sleep = sleep
        self.manager = manager
        self.incidents = incidents
        self.journal = journal
        self.switch = switch
        self.verify_controller = verify_controller
        self.timeout = timeout
        self.lock = asyncio.Lock()
        self.requalify = requalify

    async def resolve(self, incident, *, owner, action, confirmed=False, approved_switch=None):
        async with self.lock:
            if confirmed is not True or owner is None or owner is not self.manager.repair_owner:
                raise PowerError("Explicit exclusive repair required")
            if incident.reason != "switch_changed" or await self.incidents.current_incident() != incident:
                raise PowerError("Stale switch incident")
            marker = await self.journal.raw_marker()
            replacement = {"pending": False, "switch_id": self.journal.switch_id}
            if self.requalify and self.journal.switch_id is not None:
                replacement["incoherent"] = True
            retired = marker == replacement
            if retired:
                archived = await self.incidents.archived_power(incident)
                if (archived is None or not (archived.get("pending") is True
                        or (self.requalify and archived.get("incoherent") is True))
                        or archived.get("switch_id") == self.journal.switch_id):
                    raise PowerError("No archived mismatched power marker")
            elif (marker is None or not (marker["pending"] is True
                    or (self.requalify and marker.get("incoherent") is True))
                    or marker["switch_id"] == self.journal.switch_id):
                raise PowerError("No mismatched power marker")
            original = archived if retired else marker
            if action == "use_new_switch":
                if original["pending"] is not True:
                    raise PowerError("No pending ON obligation; manual verification required")
                if (self.switch is None or approved_switch != self.journal.switch_id
                        or self.switch.entity_id != approved_switch):
                    raise PowerError("New switch identity not approved")
            elif action != "power_restored_manually" or approved_switch is not None:
                raise PowerError("Invalid power repair action")
            await self.incidents.archive(incident)
            if not retired:
                await self.incidents.archive_power(incident, marker)
            if (owner is not self.manager.repair_owner
                    or await self.incidents.current_incident() != incident
                    or await self.journal.raw_marker() != marker):
                raise PowerError("Power repair authorization changed")
            try:
                async with asyncio.timeout(self.timeout):
                    if action == "use_new_switch":
                        if await self.switch.state() != "on":
                            if retired:
                                raise PowerError("Previously restored switch is no longer on")
                            await self.switch.set_power(True)
                        while await self.switch.state() != "on":
                            await self.sleep(self.poll_interval)
                    if await self.verify_controller(owner) is not True:
                        raise PowerError("Controller power or identity unconfirmed")
            except TimeoutError as exc:
                raise PowerError("Power confirmation timed out") from exc
            if (owner is not self.manager.repair_owner
                    or await self.incidents.current_incident() != incident):
                raise PowerError("Power repair authorization changed")
            if await self.journal.raw_marker() != marker:
                raise PowerError("Power marker changed during verification")
            if not retired:
                if self.requalify:
                    await self.journal.retire_mismatch(expected=marker, verified=True, requalify=True)
                else:
                    await self.journal.retire_mismatch(expected=marker, verified=True)
            return True
