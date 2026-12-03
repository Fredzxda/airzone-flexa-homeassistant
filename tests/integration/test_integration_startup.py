"""Real recovery components, simulated physical bus and storage boundaries."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from tests.fixtures.recovery import Bus, Store
from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.durable_startup import DurableStartup
from custom_components.airzone_flexa.power import PowerController
from custom_components.airzone_flexa.switch_health import SwitchHealth
from custom_components.airzone_flexa.switch_reconciliation import SwitchReconciliation
from custom_components.airzone_flexa.power import PowerError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings, plan
from custom_components.airzone_flexa.recovery import RecoveryError


class Journal:
    switch_id = "switch.flexa"
    def __init__(self, pending):
        self.marker = {"pending": pending, "switch_id": self.switch_id}
    async def raw_marker(self):
        return dict(self.marker)
    async def pending(self):
        return self.marker["pending"]
    async def mark_pending(self, pending):
        assert not self.marker.get("incoherent")
        self.marker["pending"] = pending
    async def clear_incoherent(self, *, expected, verified):
        assert expected == self.marker and verified is True
        self.marker = {"pending": False, "switch_id": self.switch_id}
    async def mark_incoherent(self, *, expected, verified):
        assert expected == self.marker and verified is True
        self.marker.update(pending=False, incoherent=True)


class Switch:
    def __init__(self, confirms):
        self.confirms = confirms
        self.calls = []
    async def state(self):
        return "on" if self.confirms else "unknown"
    async def set_power(self, enabled):
        self.calls.append(enabled)
        if not enabled:
            raise AssertionError("Startup must never cut power")
        if not self.confirms:
            raise OSError("Switch unavailable")


class StartupIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setup_system(self, stage="power_started", pending=True, confirms=False):
        self.bus = Bus()
        self.bus.words[259] = 180
        self.manager = CommandManager(self.bus)
        self.guard = SwitchHealth(configured=True)
        self.journal = Journal(pending)
        self.switch = Switch(confirms)
        self.settings = (ZoneSettings(1, 180, 300, 220, 4),)
        self.checkpoints = Store(RecoveryCheckpoint("c", self.journal.switch_id,
            4, self.settings, stage))
        self.legacy = Store()
        self.delays = []
        async def sleep(seconds):
            self.delays.append(seconds)
            await asyncio.sleep(0)
        self.now = 30
        self.power = PowerController(self.manager, self.switch, self.journal,
            switch_health=self.guard, clock=lambda: self.now, sleep=sleep)
        executor = MaintenanceExecutor(self.manager, self.legacy, sleep=sleep)
        self.recovery = DurableRecovery(self.manager, self.power, executor, [1],
            self.checkpoints, self.journal, controller_id="c",
            switch_id=self.journal.switch_id, sleep=sleep)
        async def incident():
            return None
        self.startup = DurableStartup(self.manager, self.power, self.journal,
            self.recovery, self.checkpoints, self.legacy,
            SimpleNamespace(current_incident=incident))

    async def test_unconfirmed_switch_full_recovery(self):
        self.setup_system()
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "degraded")
        self.assertEqual(self.switch.calls, [True, True, True])
        self.assertEqual(self.bus.words[259], 220)
        self.assertIn(10, self.delays)
        self.assertGreaterEqual(self.delays.count(30), 2)
        self.assertIsNone(self.checkpoints.current)
        self.assertTrue(self.journal.marker["incoherent"])
        self.assertFalse(self.manager.suspended)
        self.assertFalse(self.guard.can_restart(30))

    async def test_confirmed_switch_full_recovery(self):
        self.setup_system(confirms=True)
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        self.assertEqual(self.switch.calls, [True])
        self.assertEqual(self.bus.words[259], 220)
        self.assertIsNone(self.checkpoints.current)
        self.assertFalse(self.manager.suspended)

    async def test_changed_mode_then_retry(self):
        self.setup_system()
        self.bus.words[0] = 1
        with self.assertRaises(RecoveryError):
            await asyncio.wait_for(self.startup.run(), 2)
        self.assertTrue(self.journal.marker["pending"])
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.checkpoints.current.stage, "power_started")
        self.bus.words[0] = 4
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "degraded")
        self.assertEqual(self.switch.calls, [True] * 6)
        self.assertFalse(self.manager.suspended)
        self.assertEqual(self.bus.words[259], 220)

    async def test_register_resume_without_electrical_command(self):
        self.setup_system(stage="minimum", pending=False)
        self.journal.marker["incoherent"] = True
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "degraded")
        self.assertEqual(self.switch.calls, [])
        self.assertEqual(self.bus.words[259], 220)
        self.assertFalse(self.manager.suspended)

    async def test_prepared_checkpoint_preserved(self):
        self.setup_system(stage="prepared", pending=False, confirms=True)
        self.assertEqual(await self.startup.run(), "interrupted_preparation")
        self.assertEqual(self.switch.calls, [])
        self.assertEqual(self.checkpoints.current.stage, "prepared")
        self.assertTrue(self.manager.suspended)

    async def setup_reconciliation(self):
        self.setup_system()
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "degraded")
        async def obligations_clear():
            return (await self.checkpoints.load() is None
                    and await self.legacy.load() is None
                    and not await self.journal.pending())
        self.reconciliation = SwitchReconciliation(self.power, self.journal, obligations_clear)
        self.now = 150
        self.guard.tick(self.now, obligations_clear=True)
        self.switch.confirms = True
        self.guard.observe_switch(self.now, "on")

    async def probe(self, now):
        self.now = now
        result = await self.manager.execute(9, health_probe=True, max_attempts=1)
        self.guard.observe_probe(now, confirmed=result.status == "confirmed")

    async def test_degraded_to_normal_after_fresh_probes(self):
        await self.setup_reconciliation()
        with self.assertRaises(PowerError):
            await self.power.restart()
        await self.probe(165)
        self.assertFalse(await self.reconciliation.step())
        await self.probe(180)
        self.assertTrue(await self.reconciliation.step())
        self.assertFalse(self.journal.marker.get("incoherent", False))
        self.assertTrue(self.guard.can_restart(self.now))
        self.assertEqual(self.guard.drain_events(), ("switch_degraded", "switch_recovered"))
        self.assertEqual(self.switch.calls, [True] * 3)

    async def test_remaining_settings_prevent_electrical_release(self):
        await self.setup_reconciliation()
        self.checkpoints.current = RecoveryCheckpoint("c", self.journal.switch_id,
            4, self.settings, "minimum")
        await self.probe(165)
        await self.probe(180)
        self.assertFalse(await self.reconciliation.step())
        self.assertTrue(self.journal.marker["incoherent"])
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [True] * 3)

    async def test_restart_requires_new_evidence(self):
        await self.setup_reconciliation()
        await self.probe(165)
        await self.probe(180)
        self.assertEqual(await self.startup.run(), "degraded")
        self.assertFalse(await self.reconciliation.step())
        self.guard.observe_switch(self.now, "on")
        await self.probe(195)
        self.assertFalse(await self.reconciliation.step())
        await self.probe(210)
        self.assertTrue(await self.reconciliation.step())
        self.assertTrue(self.guard.can_restart(self.now))

    async def test_failed_storage_keeps_power_blocked(self):
        await self.setup_reconciliation()
        await self.probe(165)
        await self.probe(180)
        async def fail(**kwargs):
            raise OSError("Storage unavailable")
        self.journal.clear_incoherent = fail
        with self.assertRaises(OSError):
            await self.reconciliation.step()
        self.assertTrue(self.journal.marker["incoherent"])
        self.assertNotIn("switch_recovered", self.guard.drain_events())
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [True] * 3)

    async def interrupted_stage(self, stage, after_save):
        self.setup_system(stage="power_restored", pending=False, confirms=True)
        self.settings = (ZoneSettings(1, 180, 300, 220, 1),
                         ZoneSettings(2, 190, 290, 235, 4))
        self.bus.words.update({9: 3, 256: 2, 259: 230,
                               512: 1, 513: 190, 514: 290, 515: 230})
        self.checkpoints.current = RecoveryCheckpoint("c", self.journal.switch_id,
            4, self.settings, "power_restored")
        self.recovery.zones = (1, 2)
        self.recovery.mask = 3
        original = self.checkpoints.save
        async def save(checkpoint, *, expected):
            if checkpoint is not None and checkpoint.stage == stage:
                if after_save:
                    await original(checkpoint, expected=expected)
                raise asyncio.CancelledError()
            await original(checkpoint, expected=expected)
        self.checkpoints.save = save
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(self.startup.run(), 2)
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.switch.calls, [])
        saved = self.checkpoints.current
        words = dict(self.bus.words)
        marker = dict(self.journal.marker)
        settings = self.settings
        # Recreate all coordinators, locks, guards and in-memory storage adapters.
        self.setup_system(stage=saved.stage, pending=False, confirms=True)
        self.checkpoints.current = saved
        self.journal.marker = marker
        self.bus.words = words
        self.recovery.zones = (1, 2)
        self.recovery.mask = 3
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        self.assertIsNone(self.checkpoints.current)
        self.assertFalse(self.manager.suspended)
        self.assertEqual(self.switch.calls, [])
        for zone in settings:
            base = 256 * zone.zone
            self.assertEqual(self.bus.words[base + 3], zone.target)
            self.assertEqual(self.bus.words[base] & 5, zone.state & 5)
            self.assertEqual(self.bus.words[base + 1], zone.minimum)
            self.assertEqual(self.bus.words[base + 2], zone.maximum)
        self.assertEqual(self.bus.words[256] & 2, 2)

    async def test_interrupt_before_stage_persistence(self):
        for stage in ("enable", "minimum", "maximum", "restore_target", "restore_state", "verify"):
            with self.subTest(stage=stage):
                await self.interrupted_stage(stage, False)

    async def test_interrupt_after_stage_persistence(self):
        for stage in ("enable", "minimum", "maximum", "restore_target", "restore_state", "verify"):
            with self.subTest(stage=stage):
                await self.interrupted_stage(stage, True)

    async def interrupt_partial_write(self, stage_name, *, before_readback):
        self.setup_system(stage="power_restored", pending=False, confirms=True)
        settings = (ZoneSettings(1, 180, 300, 220, 1),
                    ZoneSettings(2, 190, 290, 235, 4))
        self.bus.words.update({9: 3, 256: 2, 259: 230,
                               512: 1, 513: 190, 514: 290, 515: 230})
        self.checkpoints.current = RecoveryCheckpoint("c", self.journal.switch_id,
            4, settings, "power_restored")
        recovery_id = self.checkpoints.current.recovery_id
        self.recovery.zones = (1, 2)
        self.recovery.mask = 3
        stage = next(item for item in plan(settings) if item.name == stage_name)
        first, second = stage.writes
        original_write, original_read = self.bus.write, self.bus.read
        first_applied = False
        first_confirmed = False
        interrupted = False

        def in_stage():
            return self.checkpoints.current.stage == stage_name

        async def write(address, value):
            nonlocal first_applied, interrupted
            if in_stage() and address == second.address:
                self.assertFalse(before_readback)
                self.assertTrue(first_confirmed)
                interrupted = True
                raise asyncio.CancelledError()
            await original_write(address, value)
            if in_stage() and address == first.address:
                first_applied = True

        async def read(address):
            nonlocal first_confirmed, interrupted
            if in_stage() and address == first.address and first_applied:
                if before_readback:
                    interrupted = True
                    raise asyncio.CancelledError()
                first_confirmed = True
            return await original_read(address)

        self.bus.write = write
        self.bus.read = read
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(self.startup.run(), 2)
        self.assertTrue(interrupted)
        self.assertTrue(first_applied)
        self.assertEqual(first_confirmed, not before_readback)
        self.assertTrue(self.manager.suspended)
        self.assertIsNone(self.manager.maintenance_owner)
        self.assertEqual(self.manager.pending, 0)
        self.assertFalse(self.manager.active_writes)
        self.assertFalse(self.manager.lock.locked())
        self.assertEqual(self.switch.calls, [])
        self.assertEqual(self.checkpoints.current.stage, stage_name)
        self.assertEqual(self.bus.words[first.address] & first.mask,
                         first.value & first.mask)
        self.assertNotEqual(self.bus.words[second.address] & second.mask,
                            second.value & second.mask)
        blocked = await self.manager.execute(259, value=225, max_attempts=1)
        self.assertEqual(blocked.status, "suspended")

        # Round-trip the real checkpoint format, not a shared Python object.
        persisted = json.loads(json.dumps(self.checkpoints.current.export()))
        words = dict(self.bus.words)
        marker = dict(self.journal.marker)
        saved = RecoveryCheckpoint.restore(persisted, controller_id="c",
            switch_id=self.journal.switch_id, zones=(1, 2))
        self.assertEqual(saved.recovery_id, recovery_id)
        self.assertEqual(saved.settings, settings)
        self.setup_system(stage=saved.stage, pending=False, confirms=True)
        self.checkpoints.current = saved
        self.journal.marker = marker
        self.bus.words = words
        self.recovery.zones = (1, 2)
        self.recovery.mask = 3
        writes = []
        original_write = self.bus.write

        async def record_write(address, value):
            writes.append(address)
            await original_write(address, value)

        self.bus.write = record_write
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        # The already-applied first write is recognized by read-before-write.
        # The second write is the first actual dispatch after startup.
        self.assertTrue(writes)
        self.assertEqual(writes[0], second.address)
        if stage.settle_seconds:
            self.assertIn(stage.settle_seconds, self.delays)
        self.assertEqual(self.switch.calls, [])
        self.assertIsNone(self.checkpoints.current)
        self.assertFalse(self.journal.marker["pending"])
        self.assertFalse(self.manager.suspended)
        for zone in settings:
            base = 256 * zone.zone
            self.assertEqual(self.bus.words[base + 3], zone.target)
            self.assertEqual(self.bus.words[base] & 5, zone.state & 5)
            self.assertEqual(self.bus.words[base + 1], zone.minimum)
            self.assertEqual(self.bus.words[base + 2], zone.maximum)
        self.assertEqual(self.bus.words[256] & 2, 2)
        result = await self.manager.execute(259, max_attempts=1)
        self.assertEqual((result.status, result.value), ("confirmed", 220))

    async def test_interrupt_between_zone_writes(self):
        for stage in ("enable", "minimum", "maximum", "restore_target", "restore_state"):
            with self.subTest(stage=stage):
                await self.interrupt_partial_write(stage, before_readback=False)

    async def test_interrupt_after_write_before_readback(self):
        for stage in ("enable", "minimum", "maximum", "restore_target", "restore_state"):
            with self.subTest(stage=stage):
                await self.interrupt_partial_write(stage, before_readback=True)

    def setup_live_restore(self):
        # The maximum-temperature stage has completed; targets still need
        # restoration. Both Tactos are present and power is already restored.
        self.setup_system(stage="restore_target", pending=False, confirms=True)
        self.settings = (ZoneSettings(1, 180, 300, 220, 1),
                         ZoneSettings(2, 190, 290, 235, 4))
        self.bus.words.update({9: 3, 256: 6, 259: 300,
                               512: 5, 513: 190, 514: 290, 515: 290})
        self.checkpoints.current = RecoveryCheckpoint("c", self.journal.switch_id,
            4, self.settings, "restore_target")
        self.recovery.zones = (1, 2)
        self.recovery.mask = 3
        self.original_checkpoint = self.checkpoints.current
        self.write_attempts = []
        self.original_write = self.bus.write
        self.original_read = self.bus.read

    async def record_write(self, address, value):
        self.write_attempts.append((address, value))
        await self.original_write(address, value)

    def assert_live_restored(self):
        self.assertIsNone(self.checkpoints.current)
        self.assertFalse(self.manager.suspended)
        self.assertIsNone(self.manager.maintenance_owner)
        self.assertEqual(self.manager.pending, 0)
        self.assertFalse(self.manager.active_writes)
        self.assertFalse(self.manager.lock.locked())
        self.assertEqual(self.switch.calls, [])
        self.assertFalse(self.journal.marker["pending"])
        for zone in self.settings:
            base = 256 * zone.zone
            self.assertEqual(self.bus.words[base + 3], zone.target)
            self.assertEqual(self.bus.words[base] & 5, zone.state & 5)
            self.assertEqual(self.bus.words[base + 1], zone.minimum)
            self.assertEqual(self.bus.words[base + 2], zone.maximum)
        self.assertEqual(self.bus.words[256] & 2, 2)

    async def assert_live_blocked(self, stage="restore_target"):
        saved = self.checkpoints.current
        self.assertIsNotNone(saved)
        self.assertEqual(saved.stage, stage)
        self.assertEqual(saved.recovery_id, self.original_checkpoint.recovery_id)
        self.assertEqual(saved.settings, self.original_checkpoint.settings)
        self.assertTrue(self.manager.suspended)
        self.assertIsNone(self.manager.maintenance_owner)
        self.assertEqual(self.manager.pending, 0)
        self.assertFalse(self.manager.active_writes)
        self.assertFalse(self.manager.lock.locked())
        self.assertEqual(self.switch.calls, [])
        self.assertFalse(self.journal.marker["pending"])
        result = await self.manager.execute(515, value=250, max_attempts=1)
        self.assertEqual(result.status, "suspended")
        with self.assertRaises(PowerError):
            await self.power.restart()
        self.assertEqual(self.switch.calls, [])

    async def test_applied_write_response_lost(self):
        self.setup_live_restore()
        faults = []
        async def write(address, value):
            await self.record_write(address, value)
            if address == 515 and not faults:
                faults.append(address)
                raise TransportError("Write applied; response lost")
        self.bus.write = write
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        self.assertEqual(faults, [515])
        self.assertEqual(self.write_attempts.count((515, 235)), 1)
        self.assertEqual(self.delays.count(5), 1)
        self.assert_live_restored()

    async def test_readback_temporarily_unavailable(self):
        self.setup_live_restore()
        faults = []
        self.bus.write = self.record_write
        async def read(address):
            if address == 515 and (515, 235) in self.write_attempts and not faults:
                faults.append(address)
                raise TransportError("Read-back unavailable")
            return await self.original_read(address)
        self.bus.read = read
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        self.assertEqual(faults, [515])
        self.assertEqual(self.write_attempts.count((515, 235)), 1)
        self.assertEqual(self.delays.count(5), 1)
        self.assert_live_restored()

    async def test_tacto_returns_during_batch_retry(self):
        self.setup_live_restore()
        absence_reads = []
        async def write(address, value):
            if address == 515:
                self.assertEqual(self.bus.words[9] & 2, 2)
            await self.record_write(address, value)
            if address == 259:
                self.bus.words[9] = 1
        async def read(address):
            if address == 9 and self.bus.words[9] == 1:
                absence_reads.append(address)
            return await self.original_read(address)
        async def sleep(seconds):
            self.delays.append(seconds)
            if seconds == 5:
                self.assertEqual(self.bus.words[515], 290)
                self.bus.words[9] = 3
            await asyncio.sleep(0)
        self.bus.write, self.bus.read = write, read
        self.recovery.executor.sleep = sleep
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        self.assertTrue(absence_reads)
        self.assertEqual(self.write_attempts.count((515, 235)), 1)
        self.assertEqual(self.delays.count(5), 1)
        self.assert_live_restored()

    async def test_write_retries_exhausted_then_explicit_retry(self):
        self.setup_live_restore()
        attempts = []
        async def write(address, value):
            if address == 515:
                attempts.append(value)
                raise TransportError("Write not applied")
            await self.record_write(address, value)
        self.bus.write = write
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2),
                         "settings_recovery_required")
        self.assertEqual(attempts, [235] * 3)
        self.assertEqual(self.delays.count(5), 2)
        self.assertEqual(self.bus.words[259], 220)
        self.assertEqual(self.bus.words[515], 290)
        await self.assert_live_blocked()
        self.bus.write = self.record_write
        manager = self.manager
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "normal")
        self.assertIs(self.manager, manager)
        self.assertEqual(self.write_attempts.count((259, 220)), 1)
        self.assertEqual(self.write_attempts.count((515, 235)), 1)
        self.assert_live_restored()

    async def test_tacto_stays_absent_then_explicit_retry(self):
        self.setup_live_restore()
        absence_reads = []
        async def write(address, value):
            self.assertNotEqual(address, 515)
            await self.record_write(address, value)
            if address == 259:
                self.bus.words[9] = 1
        async def read(address):
            if address == 9 and self.bus.words[9] == 1:
                absence_reads.append(address)
            return await self.original_read(address)
        self.bus.write, self.bus.read = write, read
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2),
                         "settings_recovery_required")
        self.assertEqual(len(absence_reads), 3)
        self.assertEqual(self.delays.count(5), 2)
        self.assertEqual(self.bus.words[515], 290)
        await self.assert_live_blocked()
        self.bus.words[9] = 3
        self.bus.write = self.record_write
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "normal")
        self.assertEqual(self.write_attempts.count((259, 220)), 1)
        self.assertEqual(self.write_attempts.count((515, 235)), 1)
        self.assert_live_restored()

    async def test_final_verification_failure_then_read_only_retry(self):
        self.setup_live_restore()
        faults = []
        self.bus.write = self.record_write
        async def read(address):
            checkpoint = self.checkpoints.current
            if (checkpoint is not None and checkpoint.stage == "verify"
                    and address == 515 and not faults):
                faults.append(address)
                raise TransportError("Final verification unavailable")
            return await self.original_read(address)
        self.bus.read = read
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2),
                         "settings_recovery_required")
        self.assertEqual(faults, [515])
        self.assertEqual(self.bus.words[515], 235)
        await self.assert_live_blocked(stage="verify")
        writes_before = list(self.write_attempts)
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "normal")
        self.assertEqual(self.write_attempts, writes_before)
        self.assert_live_restored()

    def inject_final_mismatch(self, changes):
        original_save = self.checkpoints.save
        async def save(checkpoint, *, expected):
            await original_save(checkpoint, expected=expected)
            if checkpoint is not None and checkpoint.stage == "verify":
                self.bus.words.update(changes)
        self.checkpoints.save = save

    async def test_final_mismatch_corrects_only_affected_registers(self):
        self.setup_live_restore()
        self.inject_final_mismatch({515: 290, 256: 6})
        corrections = []
        async def write(address, value):
            if self.checkpoints.current.stage == "verify":
                corrections.append((address, value))
            await self.record_write(address, value)
        self.bus.write = write
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2), "normal")
        self.assertEqual(corrections, [(515, 235), (256, 3)])
        self.assert_live_restored()

    async def test_persistent_final_mismatch_retains_checkpoint(self):
        self.setup_live_restore()
        self.inject_final_mismatch({515: 290})
        corrections = []
        original_read = self.bus.read
        async def write(address, value):
            if self.checkpoints.current.stage == "verify":
                corrections.append((address, value))
            await self.record_write(address, value)
        reads_after_correction = 0
        async def read(address):
            nonlocal reads_after_correction
            if address == 515 and corrections:
                reads_after_correction += 1
                if reads_after_correction == 2:
                    # A confirmed correction subsequently drifts again.
                    self.bus.words[515] = 290
            return await original_read(address)
        self.bus.write, self.bus.read = write, read
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2),
                         "settings_recovery_required")
        self.assertEqual(corrections, [(515, 235)])
        self.assertEqual(self.bus.words[515], 290)
        await self.assert_live_blocked(stage="verify")
        self.bus.read = original_read
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "normal")
        self.assertEqual(corrections, [(515, 235), (515, 235)])
        self.assert_live_restored()

    async def test_mismatch_and_unavailable_read_defer_correction(self):
        self.setup_live_restore()
        self.inject_final_mismatch({259: 300})
        corrections = []
        faults = []
        async def write(address, value):
            if self.checkpoints.current.stage == "verify":
                corrections.append((address, value))
            await self.record_write(address, value)
        async def read(address):
            if (self.checkpoints.current is not None
                    and self.checkpoints.current.stage == "verify"
                    and address == 515 and not faults):
                faults.append(address)
                raise TransportError("Cannot verify all targets")
            return await self.original_read(address)
        self.bus.write, self.bus.read = write, read
        self.assertEqual(await asyncio.wait_for(self.startup.run(), 2),
                         "settings_recovery_required")
        self.assertEqual(faults, [515])
        self.assertEqual(corrections, [])
        self.assertEqual(self.bus.words[259], 300)
        await self.assert_live_blocked(stage="verify")
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "normal")
        self.assertEqual(corrections, [(259, 220)])
        self.assert_live_restored()

    async def test_mode_change_blocks_final_correction(self):
        self.setup_live_restore()
        self.inject_final_mismatch({515: 290, 0: 1})
        corrections = []
        async def write(address, value):
            if self.checkpoints.current.stage == "verify":
                corrections.append((address, value))
            await self.record_write(address, value)
        self.bus.write = write
        with self.assertRaises(RecoveryError):
            await asyncio.wait_for(self.startup.run(), 2)
        self.assertEqual(corrections, [])
        await self.assert_live_blocked(stage="verify")
        self.bus.words[0] = 4
        self.assertEqual(await asyncio.wait_for(self.startup.retry(), 2), "normal")
        self.assertEqual(corrections, [(515, 235)])
        self.assert_live_restored()
