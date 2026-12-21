"""Coordinate durable full recovery and startup continuation."""
from .power import PowerController, PreparationCancelled, PowerError
from .recovery import RecoveryCoordinator, RecoveryError, TemporaryRecoveryError
from .recovery_checkpoint import RecoveryCheckpoint
from .checkpoint_executor import CheckpointExecutor
from .restoration import restoration_writes
from .registers import SYSTEM_MODE, MODE_MASK, ZONE_PRESENCE, ZONE_MIN, ZONE_MAX, zone_address, presence_mask


class DurableRecovery(RecoveryCoordinator):
    def __init__(self, manager, power, executor, zones, store, power_journal,
                 *, controller_id, switch_id, **kwargs):
        super().__init__(manager, power, executor, zones, **kwargs)
        if (power is None) != (switch_id is None):
            raise ValueError("Power controller and switch identity must agree")
        self.store = store
        self.power_journal = power_journal
        self.controller_id = controller_id
        self.switch_id = switch_id
        self.registers = CheckpointExecutor(executor, store, self.validate,
                                            stage_presence=True)

    async def validate(self, checkpoint, owner):
        if await self.power_journal.pending():
            raise RecoveryError("Power not confirmed")
        await self._validate_live(checkpoint, owner)

    async def _validate_live(self, checkpoint, owner):
        if owner is None or owner is not self.manager.maintenance_owner:
            raise RecoveryError("Exclusive maintenance required")
        if await self._read(owner, ZONE_PRESENCE) & self.mask != self.mask:
            raise TemporaryRecoveryError("Missing zones")
        if await self._read(owner, SYSTEM_MODE) & MODE_MASK != checkpoint.mode:
            raise RecoveryError("Operating mode changed")
        for zone in checkpoint.settings:
            for offset, expected in ((ZONE_MIN, zone.minimum), (ZONE_MAX, zone.maximum)):
                if await self._read(owner, zone_address(zone.zone, offset)) != expected:
                    raise RecoveryError("Zone limits changed")

    async def _restore_degraded(self, checkpoint, owner):
        """Reconcile live power evidence, then resume the complete register sequence."""
        if not isinstance(self.power, PowerController) or self.power.switch_health is None:
            raise RecoveryError("Switch supervision required for degraded recovery")
        guard = self.power.switch_health
        guard.observe_switch(self.power.clock(), "unknown")
        guard.invalidate(self.power.clock())
        marker = await self.power_journal.raw_marker()
        # Maintenance ownership continues to block ordinary callers.
        # The electrical operation has returned; allow only owned Modbus checks.
        was_manual = "manual" in self.manager.suspension_reasons
        self.manager.resume(reason="manual")
        try:
            await self._wait(owner)
            await self._validate_live(checkpoint, owner)
            await self.power_journal.mark_incoherent(expected=marker, verified=True)
            guard.hold_incoherence(self.power.clock())
        except BaseException:
            if was_manual:
                self.manager.suspend(reason="manual")
            raise
        if checkpoint.stage == "power_started":
            checkpoint = await self._advance(checkpoint, "power_restored")
        return await self.registers.run(checkpoint, owner=owner)

    async def _advance(self, checkpoint, stage):
        next_checkpoint = checkpoint.advance(stage)
        await self.store.save(next_checkpoint, expected=checkpoint)
        return next_checkpoint

    async def run(self, settings, *, approved_mode, require_all_absent=False):
        if self.power is None:
            raise RecoveryError("Automatic power cycling is not configured")
        checkpoint = RecoveryCheckpoint(self.controller_id, self.switch_id,
            approved_mode, tuple(sorted(settings, key=lambda z: z.zone)))
        if tuple(z.zone for z in checkpoint.settings) != self.zones:
            raise RecoveryError("Incomplete configured-zone snapshot")
        return await self._operate(checkpoint, fresh=True,
                                   require_all_absent=require_all_absent)

    async def prepare_manual(self, settings, *, approved_mode):
        """Persist settings before asking the user to cycle power manually."""
        if self.power is not None:
            raise RecoveryError("Manual pathway requires no configured switch")
        checkpoint = RecoveryCheckpoint(self.controller_id, None, approved_mode,
            tuple(sorted(settings, key=lambda z: z.zone)))
        if tuple(z.zone for z in checkpoint.settings) != self.zones:
            raise RecoveryError("Incomplete configured-zone snapshot")
        owner = self.manager.begin_maintenance()
        try:
            await self.manager.drain()
            if await self.store.load() is not None or await self.power_journal.pending() or await self.executor.journal.load() is not None:
                raise RecoveryError("Existing recovery obligation")
            await self.store.save(checkpoint, expected=None)
            return checkpoint
        finally:
            self.manager.end_maintenance(owner, resolved=False)

    async def confirm_manual(self, *, checkpoint, confirmed=False):
        if self.power is not None or confirmed is not True:
            raise RecoveryError("Explicit manual power restoration confirmation required")
        return await self._operate(checkpoint, fresh=False, manual_confirmed=True)

    async def cancel_manual(self, *, checkpoint, confirmed=False):
        """Cancel only before register stages, without writing any register."""
        if self.power is not None or confirmed is not True:
            raise RecoveryError("Explicit manual cancellation required")
        owner = self.manager.begin_maintenance()
        resolved = False
        try:
            await self.manager.drain()
            current = await self.store.load()
            if current is None or current != checkpoint or current.stage != "prepared":
                raise RecoveryError("Stale or already started manual recovery")
            if await self.executor.journal.load() is not None or await self.power_journal.pending():
                raise RecoveryError("Existing recovery obligation")
            await self.validate(current, owner)
            for write in restoration_writes(current.settings):
                observed = await self._read(owner, write.address, write.presence)
                if observed & write.mask != write.value & write.mask:
                    raise RecoveryError("Live settings differ; restoration required")
            await self.validate(current, owner)
            if await self.executor.journal.load() is not None or await self.power_journal.pending():
                raise RecoveryError("Existing recovery obligation")
            await self.store.cancel_manual(expected=current)
            resolved = True
            return True
        finally:
            self.manager.end_maintenance(owner, resolved=resolved)

    async def resume(self):
        return await self._operate(None, fresh=False)

    async def retry_prepared(self, *, checkpoint, confirmed=False):
        """Explicit new authorization of an intact pre-dispatch checkpoint.

        Never use startup continuation to issue OFF. Retain the saved
        settings and identity, require live absence and the same mode,
        and use a new qualified electrical reservation.
        """
        if (confirmed is not True or not isinstance(self.power, PowerController)
                or checkpoint is None or checkpoint.stage != "prepared"
                or checkpoint.controller_id != self.controller_id
                or checkpoint.switch_id != self.switch_id
                or tuple(z.zone for z in checkpoint.settings) != self.zones):
            raise RecoveryError("Explicit matching prepared checkpoint required")
        return await self._operate(checkpoint, fresh=False, retry_prepared=True,
                                   require_all_absent=True)

    async def resume_after_unconfirmed_power(self, *, expected):
        """Startup-only handoff after an ON restoration attempt has ended."""
        if not isinstance(self.power, PowerController) or self.power.switch_health is None:
            raise RecoveryError("Supervised power recovery required")
        if expected is None or expected.stage == "prepared" or expected.switch_id != self.switch_id:
            raise RecoveryError("No matching started recovery")
        if self.power.lock.locked() or self.power.status != "failed":
            raise RecoveryError("Electrical operation not confirmed finished")
        if "startup" not in self.manager.suspension_reasons:
            raise RecoveryError("Startup protection required")
        # No ordinary producers may run during startup. Establish maintenance
        # before removing startup/manual protection.
        self.manager.suspend(reason="maintenance")
        was_manual = "manual" in self.manager.suspension_reasons
        self.manager.resume(reason="manual")
        owner = None
        resolved = False
        electrical_resolved = False
        try:
            owner = self.manager.begin_maintenance()
            await self.manager.drain()
            if await self.store.load() != expected or await self.executor.journal.load() is not None:
                raise RecoveryError("Recovery evidence changed")
            if not await self.power_journal.pending():
                raise RecoveryError("Pending power evidence required")
            self.manager.resume(reason="startup")
            failures = await self._restore_degraded(expected, owner)
            electrical_resolved = True
            resolved = not failures
            return failures
        finally:
            if not resolved:
                self.manager.suspend(reason="startup")
                if was_manual and not electrical_resolved:
                    self.manager.suspend(reason="manual")
            if owner is not None:
                self.manager.end_maintenance(owner, resolved=resolved)

    async def _read_before_cut(self, owner, address):
        """Bound transient read failures within the existing 30 s reservation.

        No write is attempted; a confirmed contradictory value is returned
        immediately for the caller to reject. An unconfirmed result is a clean
        pre-dispatch cancellation, not an interrupted electrical operation.
        """
        result = await self.manager.execute(address, owner=owner, timeout=10,
                                            max_attempts=3)
        if result.status != "confirmed" or result.value is None:
            raise PreparationCancelled(f"Unconfirmed pre-cut register {address}")
        return result.value

    async def _operate(self, checkpoint, *, fresh, manual_confirmed=False,
                       require_all_absent=False, retry_prepared=False):
        reservation = None
        if (fresh or retry_prepared) and isinstance(self.power, PowerController):
            reservation = self.power.reserve_restart()
        try:
            owner = self.manager.begin_maintenance()
        except BaseException:
            if reservation is not None:
                self.power.cancel_reservation(reservation)
            raise
        resolved = False
        try:
            await self.manager.drain()
            saved = await self.store.load()
            if await self.executor.journal.load() is not None:
                raise RecoveryError("Legacy restoration requires separate resolution")
            pending = await self.power_journal.pending()
            if fresh:
                if saved is not None or pending:
                    raise RecoveryError("Existing recovery obligation")
                await self.store.save(checkpoint, expected=None)
            else:
                if manual_confirmed and (saved is None or checkpoint != saved):
                    raise RecoveryError("Stale manual confirmation")
                if retry_prepared and (saved != checkpoint or pending):
                    raise RecoveryError("Prepared checkpoint or power evidence changed")
                checkpoint = saved
                if checkpoint is None:
                    if pending:
                        raise RecoveryError("Unassociated power obligation")
                    resolved = True
                    return []
            if self.power is None:
                if pending:
                    raise RecoveryError("Pending electrical obligation requires intervention")
                if checkpoint.stage in ("prepared", "power_started"):
                    if not manual_confirmed:
                        raise RecoveryError("Awaiting manual power restoration confirmation")
                    await self._wait(owner)
                    await self.validate(checkpoint, owner)
                    if checkpoint.stage == "prepared":
                        checkpoint = await self._advance(checkpoint, "power_started")
                    checkpoint = await self._advance(checkpoint, "power_restored")
                elif manual_confirmed:
                    raise RecoveryError("Manual restoration already confirmed")
            elif checkpoint.stage == "prepared":
                if not (fresh or retry_prepared):
                    raise RecoveryError("Interrupted preparation requires explicit resolution")
                if pending or await self.power.switch.state() != "on":
                    if (fresh or retry_prepared) and not pending:
                        raise PreparationCancelled("Unexpected switch state before cut")
                    raise RecoveryError("Unexpected power state")
                # Retry only unavailable reads, never contradictory evidence.
                # This is still before any electrical dispatch.
                if await self._read_before_cut(owner, SYSTEM_MODE) & MODE_MASK != checkpoint.mode:
                    raise PreparationCancelled("Operating mode changed before cut")
                if require_all_absent:
                    # An ordinary probe authorized the request, but the
                    # situation may have changed during durable preparation.
                    # Unknown communication is never evidence of absence.
                    presence = await self._read_before_cut(owner, ZONE_PRESENCE)
                    if presence & self.mask:
                        raise PreparationCancelled("A Tacto returned before cut")
                checkpoint = await self._advance(checkpoint, "power_started")
                try:
                    if reservation is not None:
                        await self.power.restart(owner=owner, reservation=reservation)
                    else:
                        await self.power.restart(owner=owner)
                except PreparationCancelled:
                    raise
                except PowerError:
                    if not await self.power_journal.pending():
                        raise
                    failures = await self._restore_degraded(checkpoint, owner)
                    resolved = not failures
                    return failures
                checkpoint = await self._advance(checkpoint, "power_restored")
            elif checkpoint.stage == "power_started":
                if pending:
                    try:
                        await self.power.recover_interrupted()
                    except PowerError:
                        failures = await self._restore_degraded(checkpoint, owner)
                        resolved = not failures
                        return failures
                elif await self.power.switch.state() != "on":
                    failures = await self._restore_degraded(checkpoint, owner)
                    resolved = not failures
                    return failures
                # No second cut, even if the previous cut cannot be proven.
                checkpoint = await self._advance(checkpoint, "power_restored")
            elif pending:
                raise RecoveryError("Unexpected pending power obligation")
            elif isinstance(self.power, PowerController) and await self.power.switch.state() != "on":
                failures = await self._restore_degraded(checkpoint, owner)
                resolved = not failures
                return failures
            await self._wait(owner)
            failures = await self.registers.run(checkpoint, owner=owner)
            resolved = not failures
            return failures
        except PreparationCancelled:
            # Only this invocation knows whether it dispatched an electrical command.
            # Never infer no dispatch from a checkpoint loaded after restart.
            if (fresh and reservation is not None
                    and checkpoint.stage in ("prepared", "power_started")
                    and "manual" not in self.manager.suspension_reasons
                    and await self.power_journal.pending() is False
                    and await self.executor.journal.load() is None
                    and self.manager.maintenance_owner is owner):
                await self.store.cancel_unstarted(expected=checkpoint, no_dispatch=True)
                resolved = True
            raise
        finally:
            if reservation is not None:
                self.power.cancel_reservation(reservation)
            self.manager.end_maintenance(owner, resolved=resolved)
