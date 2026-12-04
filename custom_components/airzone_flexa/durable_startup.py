"""Startup routing before any ordinary producers or power authorization."""
import asyncio
from .power import PowerError


class DurableStartup:
    def __init__(self, manager, power, journal, recovery, checkpoints, legacy, incidents,
                 *, inventory=None):
        self.manager = manager
        self.power = power
        self.journal = journal
        self.recovery = recovery
        self.checkpoints = checkpoints
        self.legacy = legacy
        self.incidents = incidents
        self.inventory = inventory
        self.lock = asyncio.Lock()

    async def retry(self):
        """Explicit retry of a blocked startup, never a new recovery request."""
        return await self.run(retry=True)

    async def run(self, *, retry=False):
        async with self.lock:
            if retry and "startup" not in self.manager.suspension_reasons:
                raise RuntimeError("No blocked startup to retry")
            if self.manager.maintenance_owner is not None:
                raise RuntimeError("Maintenance already active")
            if self.manager.suspension_reasons - {"startup", "manual", "maintenance", "health"}:
                raise RuntimeError("Separate intervention required")
            self.manager.suspend(reason="startup")
            try:
                await self.manager.drain()
                guard = None if self.power is None else self.power.switch_health
                if guard is not None:
                    now = self.power.clock()
                    guard.invalidate(now)
                    guard.observe_switch(now, "unknown")
                marker = await self.journal.raw_marker()
                incoherent = marker is not None and marker.get("incoherent") is True
                # Check raw identity before pending(), which deliberately raises
                # on a mismatched switch. Never send ON to an unapproved switch.
                if (marker is not None and (marker["pending"] or incoherent)
                        and marker["switch_id"] != self.journal.switch_id):
                    return "switch_intervention"
                pending = await self.journal.pending()
                if incoherent:
                    if guard is None:
                        return "switch_intervention"
                    guard.hold_incoherence(self.power.clock())
                unconfirmed = False
                if pending:
                    if self.power is None:
                        return "switch_intervention"
                    # Restore power before reading potentially corrupt settings.
                    # Only ON commands are permitted by recover_interrupted.
                    try:
                        await self.power.recover_interrupted()
                    except PowerError:
                        unconfirmed = True
                    except Exception:
                        return "power_recovery_required"
                    if not unconfirmed:
                        # An ON confirmation alone is not proof that the durable
                        # obligation has been cleared.
                        current_marker = await self.journal.raw_marker()
                        if (current_marker is None or current_marker["pending"]
                                or current_marker.get("incoherent", False)
                                or current_marker["switch_id"] != self.journal.switch_id
                                or await self.journal.pending()):
                            return "power_recovery_required"
                # A known electrical obligation has already received its ON
                # attempt. Only now require the remaining inventory to be intact.
                if self.inventory is not None:
                    await self.inventory.validate()
                    if await self.incidents.history_review_required():
                        # Lost approvals cannot be inferred from surviving snapshots.
                        # Electrical recovery retains priority, but never replay
                        # settings until a new explicit review is established.
                        if unconfirmed:
                            return "power_recovery_required"
                        if await self.incidents.current_incident() is not None:
                            return "incident"
                        return "incident_history_review"
                checkpoint = await self.checkpoints.load()
                legacy = await self.legacy.load()
                incident = await self.incidents.current_incident()
                if incident is not None:
                    return "incident"
                if legacy is not None:
                    return "conflicting_settings" if checkpoint is not None else "legacy_recovery"
                if unconfirmed:
                    if (checkpoint is None or checkpoint.stage == "prepared"
                            or checkpoint.switch_id != self.journal.switch_id):
                        return "power_recovery_required"
                    failures = await self.recovery.resume_after_unconfirmed_power(expected=checkpoint)
                    if failures:
                        self.manager.suspend(reason="startup")
                        return "settings_recovery_required"
                    return "degraded"
                if checkpoint is None:
                    if self.manager.suspension_reasons & {"manual", "maintenance"}:
                        return "intervention_required"
                    self.manager.resume(reason="startup")
                    return "degraded" if incoherent else "normal"
                if checkpoint.stage == "prepared":
                    return "await_manual_confirmation" if checkpoint.switch_id is None else "interrupted_preparation"
                if checkpoint.switch_id is None and checkpoint.stage == "power_started":
                    return "await_manual_confirmation"
                # Preserve maintenance protection across retry handoff, even
                # if producers have already been started in blocked mode.
                self.manager.suspend(reason="maintenance")
                if "manual" in self.manager.suspension_reasons:
                    if not incoherent or not retry:
                        return "power_recovery_required"
                    # Durable incoherence proves the earlier live validation.
                    # The resumed coordinator will validate again before writes.
                    self.manager.resume(reason="manual")
                self.manager.resume(reason="startup")
                failures = await self.recovery.resume()
                if failures:
                    self.manager.suspend(reason="startup")
                    return "settings_recovery_required"
                marker = await self.journal.raw_marker()
                return "degraded" if marker is not None and marker.get("incoherent") is True else "normal"
            except BaseException:
                self.manager.suspend(reason="startup")
                raise
