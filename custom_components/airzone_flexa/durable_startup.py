"""Startup routing before any ordinary producers or power authorization."""
import asyncio
from .power import PowerError
from .retry_fault import TransientRecoveryFailure
from .historical_settings import historical_settings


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
        self.attempt_id = 0
        self.retryable = False
        self.recovery_executed = False

    async def retry(self, *, expected_attempt=None, expected_epoch=None):
        """Explicit retry of a blocked startup, never a new recovery request."""
        return await self.run(retry=True, expected_attempt=expected_attempt,
                              expected_epoch=expected_epoch)

    async def run(self, *, retry=False, expected_attempt=None, expected_epoch=None):
        async with self.lock:
            if (expected_attempt is not None and expected_attempt != self.attempt_id
                    or expected_epoch is not None
                    and expected_epoch != self.manager.maintenance_epoch):
                return "retry_superseded"
            self.attempt_id += 1
            self.retryable = False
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
                try:
                    marker = await self.journal.raw_marker()
                except (RuntimeError, ValueError, KeyError, TypeError):
                    if self.inventory is not None and await self.inventory.global_recovery_active():
                        return "global_recovery"
                    raise
                incoherent = marker is not None and marker.get("incoherent") is True
                # Check raw identity before pending(), which deliberately raises
                # on a mismatched switch. Never send ON to an unapproved switch.
                if (marker is not None
                        and (marker["pending"] or incoherent or self.inventory is not None)
                        and marker["switch_id"] != self.journal.switch_id):
                    if self.inventory is not None and await self.inventory.global_recovery_active():
                        return "global_recovery"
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
                    self.recovery_executed = True
                    try:
                        await self.power.recover_interrupted()
                    except PowerError:
                        unconfirmed = True
                    except TransientRecoveryFailure:
                        self.retryable = True
                        return "power_recovery_required"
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
                    if await self.inventory.global_recovery_active():
                        if unconfirmed:
                            self.retryable = True
                            return "power_recovery_required"
                        return "global_recovery"
                    await self.inventory.validate()
                    if await self.incidents.history_review_required():
                        # Lost approvals cannot be inferred from surviving snapshots.
                        # Electrical recovery retains priority, but never replay
                        # settings until a new explicit review is established.
                        if unconfirmed:
                            self.retryable = True
                            return "power_recovery_required"
                        if await self.incidents.current_incident() is not None:
                            return "incident"
                        return "incident_history_review"
                # Explicit incident ownership takes precedence over parsing a
                # checkpoint that may still refer to the former switch. No
                # automatic register replay is allowed until it is resolved.
                if self.inventory is not None:
                    active = await self.incidents.current_incident()
                    if active is not None:
                        # An unconfirmed matching ON remains an electrical
                        # obligation. Do not route to a settings dialog that
                        # cannot pass its power guard until ON is confirmed.
                        if unconfirmed:
                            self.retryable = True
                            return "power_recovery_required"
                        return "incident"
                    # A compatible prior-switch snapshot is historical data,
                    # not a checkpoint to replay. Route to fresh settings
                    # approval even if no switch-change incident was created.
                    raw = await self.checkpoints.raw_checkpoint()
                    if (isinstance(raw, dict) and "switch_id" in raw
                            and raw["switch_id"] != self.journal.switch_id):
                        if unconfirmed:
                            self.retryable = True
                            return "power_recovery_required"
                        current_marker = await self.journal.raw_marker()
                        if (current_marker is None or current_marker["pending"]
                                or current_marker["switch_id"] != self.journal.switch_id):
                            return "switch_intervention"
                        historical_settings(raw,
                            controller_id=self.checkpoints.identity["controller_id"],
                            zones=self.checkpoints.identity["zones"])
                        return "conflicting_settings"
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
                        self.retryable = True
                        return "power_recovery_required"
                    self.recovery_executed = True
                    failures = await self.recovery.resume_after_unconfirmed_power(expected=checkpoint)
                    if failures:
                        self.retryable = self._transient_failures(failures)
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
                self.recovery_executed = True
                failures = await self.recovery.resume()
                if failures:
                    self.retryable = self._transient_failures(failures)
                    self.manager.suspend(reason="startup")
                    return "settings_recovery_required"
                marker = await self.journal.raw_marker()
                return "degraded" if marker is not None and marker.get("incoherent") is True else "normal"
            except BaseException as err:
                self.retryable = isinstance(err, TransientRecoveryFailure)
                self.manager.suspend(reason="startup")
                raise

    @staticmethod
    def _transient_failures(failures):
        # A confirmed mismatch is not proof of a communication outage.
        return all(getattr(f, "status", None) == "verification_unavailable"
                   or (getattr(f, "status", None) == "expired"
                       and getattr(f, "observed", None) is None)
                   for f in failures)
