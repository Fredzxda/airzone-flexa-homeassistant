"""Reconcile durable electrical incoherence using passive switch evidence."""
import asyncio


class SwitchReconciliation:
    def __init__(self, power, journal, obligations_clear):
        self.power = power
        self.journal = journal
        self.guard = power.switch_health
        if self.guard is None:
            raise ValueError("Switch supervision required")
        self.obligations_clear = obligations_clear
        self.lock = asyncio.Lock()

    async def step(self):
        """Runtime calls after ordinary probes; no Modbus traffic is added.

        Runtime must serialize this with all other recovery/repair mutations.
        """
        async with self.lock:
            async with self.power.lock:
                marker = await self.journal.raw_marker()
                now = self.power.clock()
                if marker is not None and marker.get("incoherent") is True:
                    self.guard.hold_incoherence(now)
                    if marker["switch_id"] != self.journal.switch_id:
                        return False
                    if self.power.manager.maintenance_owner is not None:
                        return False
                    if self.power.manager.suspension_reasons:
                        return False
                    if not self.guard.evidence_ready(now):
                        return False
                    revision = self.guard.switch_revision
                    if await self.obligations_clear() is not True:
                        return False
                    if await self.power.switch.state() != "on":
                        return False
                    if (revision != self.guard.switch_revision
                            or not self.guard.evidence_ready(self.power.clock())):
                        return False
                    await self.journal.clear_incoherent(expected=marker, verified=True)
                    # Recheck after the awaited durable write. A switch transition
                    # during storage must not produce a recovery notification.
                    if (revision != self.guard.switch_revision
                            or not self.guard.evidence_ready(self.power.clock())
                            or self.power.manager.maintenance_owner is not None
                            or self.power.manager.suspension_reasons):
                        current = await self.journal.raw_marker()
                        await self.journal.mark_incoherent(expected=current, verified=True)
                        return False
                    self.guard.release_incoherence(self.power.clock())
                    self.guard.tick(self.power.clock(), obligations_clear=True)
                    return True
                # A failed or interrupted clear must not silently release the hold.
                if self.guard.persisted_incoherence:
                    return False
                return False
