import unittest
import asyncio
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.recovery import RecoveryError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings


from tests.fixtures.recovery import Bus, Store


class Power:
    def __init__(self):
        self.switch = self
        self.cuts = 0
        self.restores = 0
        self.flag = False
    async def state(self):
        return "off" if self.flag else "on"
    async def pending(self):
        return self.flag
    async def restart(self, *, owner):
        self.cuts += 1
    async def recover_interrupted(self):
        self.restores += 1
        self.flag = False


class DurableTests(unittest.IsolatedAsyncioTestCase):
    def setup_recovery(self, stage=None):
        self.settings = (ZoneSettings(1, 180, 300, 220, 4),)
        self.bus = Bus()
        self.manager = CommandManager(self.bus)
        self.power = Power()
        self.store = Store(None if stage is None else RecoveryCheckpoint(
            "c", "s", 4, self.settings, stage))
        async def sleep(seconds):
            pass
        executor = MaintenanceExecutor(self.manager, Store(), sleep=sleep)
        return DurableRecovery(self.manager, self.power, executor, [1],
            self.store, self.power, controller_id="c", switch_id="s", sleep=sleep)

    async def test_fresh_recovery(self):
        recovery = self.setup_recovery()
        self.assertEqual(await recovery.run(self.settings, approved_mode=4), [])
        self.assertEqual(self.power.cuts, 1)
        self.assertIsNone(self.store.current)

    async def test_pending_power_resume(self):
        recovery = self.setup_recovery("power_started")
        self.power.flag = True
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.power.restores, 1)

    async def test_register_resume_no_cut(self):
        recovery = self.setup_recovery("minimum")
        self.bus.words[259] = 180
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.bus.words[259], 220)

    async def test_post_power_maximum_timeout_then_success(self):
        from custom_components.airzone_flexa.command_manager import TransportError
        recovery = self.setup_recovery("power_restored")
        self.manager.retry_delay = 0.001
        self.bus.words[259] = 180
        original = self.bus.read
        attempts = 0

        async def read(address):
            nonlocal attempts
            if address == 258:
                attempts += 1
                if attempts == 1:
                    raise TransportError("isolated post-power timeout")
            return await original(address)

        self.bus.read = read
        self.assertEqual(await recovery.resume(), [])
        self.assertGreaterEqual(attempts, 2)
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.power.restores, 0)
        self.assertEqual(self.bus.words[259], 220)
        self.assertIsNone(self.store.current)
        self.assertFalse(self.manager.suspended)

    async def test_post_power_timeout_exhausted_then_resume_without_cut(self):
        from custom_components.airzone_flexa.command_manager import TransportError
        from custom_components.airzone_flexa.recovery import TemporaryRecoveryError
        recovery = self.setup_recovery("power_restored")
        self.manager.retry_delay = 0.001
        self.bus.words[259] = 180
        original = self.bus.read
        attempts = 0

        async def read(address):
            nonlocal attempts
            if address == 258:
                attempts += 1
                raise TransportError("post-power timeout")
            return await original(address)

        self.bus.read = read
        with self.assertRaises(TemporaryRecoveryError):
            await recovery.resume()
        self.assertEqual(attempts, 3)
        self.assertEqual(self.store.current.stage, "power_restored")
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.bus.words[259], 180)
        self.bus.read = original
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.power.restores, 0)
        self.assertEqual(self.bus.words[259], 220)
        self.assertIsNone(self.store.current)
        self.assertFalse(self.manager.suspended)

    async def test_post_power_confirmed_limit_change_blocks_without_retry(self):
        recovery = self.setup_recovery("power_restored")
        self.bus.words[258] = 290
        original = self.bus.read
        attempts = 0

        async def read(address):
            nonlocal attempts
            if address == 258:
                attempts += 1
            return await original(address)

        self.bus.read = read
        with self.assertRaisesRegex(RecoveryError, "Zone limits changed"):
            await recovery.resume()
        self.assertEqual(attempts, 1)
        self.assertEqual(self.power.cuts, 0)
        self.assertEqual(self.store.current.stage, "power_restored")
        self.assertTrue(self.manager.suspended)

    async def test_changed_mode_blocks(self):
        recovery = self.setup_recovery("minimum")
        self.bus.words[0] = 0
        with self.assertRaisesRegex(RecoveryError, "Operating mode changed"):
            await recovery.resume()
        self.assertEqual(self.store.current.stage, "minimum")
        self.assertTrue(self.manager.suspended)

    async def test_four_zone_recovery_reads_presence_only_at_boundaries_and_writes(self):
        recovery = self.setup_recovery("power_restored")
        self.settings = tuple(ZoneSettings(z, 180, 300, 220, 4)
                              for z in range(1, 5))
        self.store.current = RecoveryCheckpoint("c", "s", 4, self.settings,
                                                "power_restored")
        recovery.zones = (1, 2, 3, 4)
        recovery.mask = 15
        self.bus.words[9] = 15
        for z in recovery.zones:
            self.bus.words.update({256*z: 0, 256*z+1: 180,
                                   256*z+2: 300, 256*z+3: 230})
        reads = []
        original = self.bus.read
        async def read(address):
            reads.append(address)
            return await original(address)
        self.bus.read = read
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(reads.count(9), 28)
        self.assertIsNone(self.store.current)
        self.assertEqual(self.power.cuts, 0)
        self.assertFalse(self.manager.suspended)
        for z in recovery.zones:
            self.assertEqual(self.bus.words[256*z+3], 220)
            self.assertEqual(self.bus.words[256*z] & 5, 4)

    async def test_zone_loss_on_failed_stage_operation_blocks_absent_zone_writes(self):
        from custom_components.airzone_flexa.command_manager import TransportError
        from custom_components.airzone_flexa.recovery import TemporaryRecoveryError
        recovery = self.setup_recovery("minimum")
        self.settings = tuple(ZoneSettings(z, 180, 300, 220, 4)
                              for z in (1, 2))
        self.store.current = RecoveryCheckpoint("c", "s", 4, self.settings, "minimum")
        recovery.zones = (1, 2)
        recovery.mask = 3
        self.bus.words.update({9: 3, 512: 4, 513: 180, 514: 300, 515: 220})
        original = self.bus.read
        async def read(address):
            if address == 259:
                self.bus.words[9] = 2
                raise TransportError("Tacto lost during stage")
            return await original(address)
        self.bus.read = read
        writes = []
        original_write = self.bus.write
        async def write(address, value):
            writes.append(address)
            await original_write(address, value)
        self.bus.write = write
        failures = await recovery.resume()
        self.assertEqual([f.address for f in failures], [259])
        # Zone 1 vanished, zone 2 is still present and can be restored.
        self.assertNotIn(259, writes)
        self.assertIn(515, writes)
        self.assertEqual(self.store.current.stage, "minimum")
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.power.cuts, 0)

    async def test_zone_loss_between_stages_keeps_checkpoint(self):
        from custom_components.airzone_flexa.recovery import TemporaryRecoveryError
        recovery = self.setup_recovery("minimum")
        async def sleep(seconds):
            self.bus.words[9] = 0
        recovery.executor.sleep = sleep
        with self.assertRaises(TemporaryRecoveryError):
            await recovery.resume()
        self.assertEqual(self.store.current.stage, "minimum")
        self.assertEqual(self.bus.words[259], 180)
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.power.cuts, 0)


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    setup_recovery = DurableTests.setup_recovery
    def setup_real_power(self):
        from custom_components.airzone_flexa.power import PowerController
        from custom_components.airzone_flexa.switch_health import SwitchHealth
        from test_power import Switch
        recovery = self.setup_recovery()
        self.switch = Switch()
        self.guard = SwitchHealth(configured=True)
        self.guard.observe_switch(0, "on")
        self.guard.observe_probe(15, confirmed=True)
        self.guard.observe_probe(30, confirmed=True)
        self.guard.tick(30, obligations_clear=True)
        self.now = 30
        journal = self.power
        async def mark(pending):
            journal.flag = pending
        journal.mark_pending = mark
        recovery.power = PowerController(self.manager, self.switch, journal,
            switch_health=self.guard, clock=lambda: self.now, sleep=recovery.sleep)
        async def cancel(*, expected, no_dispatch):
            assert no_dispatch is True and self.store.current == expected
            self.store.current = None
        self.store.cancel_unstarted = cancel
        return recovery

    async def test_expired_preparation_releases_maintenance(self):
        from custom_components.airzone_flexa.power import PreparationCancelled
        recovery = self.setup_real_power()
        original = self.store.save
        async def save(checkpoint, *, expected):
            await original(checkpoint, expected=expected)
            self.now = 60
        self.store.save = save
        with self.assertRaises(PreparationCancelled):
            await recovery.run(self.settings, approved_mode=4)
        self.assertIsNone(self.store.current)
        self.assertFalse(self.manager.suspended)
        self.assertEqual(self.switch.calls, [])

    async def test_revoked_preparation_releases_maintenance(self):
        from custom_components.airzone_flexa.power import PreparationCancelled
        recovery = self.setup_real_power()
        original = self.store.save
        async def save(checkpoint, *, expected):
            await original(checkpoint, expected=expected)
            self.guard.observe_switch(30, "unknown")
        self.store.save = save
        with self.assertRaises(PreparationCancelled):
            await recovery.run(self.settings, approved_mode=4)
        self.assertIsNone(self.store.current)
        self.assertFalse(self.manager.suspended)
        self.assertEqual(self.switch.calls, [])

    async def test_pre_cut_mode_timeout_then_success_recovers_once(self):
        from custom_components.airzone_flexa.command_manager import TransportError
        recovery = self.setup_real_power()
        self.manager.retry_delay = 0.001
        self.manager.suspend(reason="health")
        self.bus.words[9] = 0
        original_read = self.bus.read
        mode_reads = 0

        async def read(address):
            nonlocal mode_reads
            if address == 0:
                mode_reads += 1
                if mode_reads == 1:
                    raise TransportError("isolated timeout")
            return await original_read(address)

        self.bus.read = read
        original_power = self.switch.set_power

        async def set_power(enabled):
            await original_power(enabled)
            if enabled:
                self.bus.words[9] = 1

        self.switch.set_power = set_power
        self.assertEqual(await recovery.run(self.settings, approved_mode=4,
                                            require_all_absent=True), [])
        self.assertGreaterEqual(mode_reads, 2)
        self.assertEqual(self.switch.calls, [False, True])
        self.assertIsNone(self.store.current)

    async def test_pre_cut_reads_exhausted_leave_health_probes_allowed(self):
        from custom_components.airzone_flexa.command_manager import TransportError
        from custom_components.airzone_flexa.power import PreparationCancelled
        for address in (0, 9):
            with self.subTest(address=address):
                recovery = self.setup_real_power()
                self.manager.retry_delay = 0.001
                self.manager.suspend(reason="health")
                self.bus.words[9] = 0
                original_read = self.bus.read
                attempts = []

                async def read(reg):
                    if reg == address:
                        attempts.append(reg)
                        raise TransportError("no response")
                    return await original_read(reg)

                self.bus.read = read
                with self.assertRaisesRegex(PreparationCancelled, f"register {address}"):
                    await recovery.run(self.settings, approved_mode=4,
                                       require_all_absent=True)
                self.assertEqual(len(attempts), 3)
                self.assertEqual(self.switch.calls, [])
                self.assertIsNone(self.store.current)
                self.assertEqual(self.manager.suspension_reasons, {"health"})
                self.bus.read = original_read
                probe = await self.manager.execute(9, health_probe=True)
                self.assertEqual(probe.status, "confirmed")
                self.assertEqual(probe.value, 0)
                blocked = await self.manager.execute(0, value=1)
                self.assertEqual(blocked.status, "suspended")

    async def test_pre_cut_contradiction_never_retried_or_dispatched(self):
        from custom_components.airzone_flexa.power import PreparationCancelled
        for address, word in ((0, 1), (9, 1)):
            with self.subTest(address=address):
                recovery = self.setup_real_power()
                self.manager.suspend(reason="health")
                self.bus.words[9] = 0
                self.bus.words[address] = word
                original_read = self.bus.read
                reads = []

                async def read(reg):
                    reads.append(reg)
                    return await original_read(reg)

                self.bus.read = read
                with self.assertRaises(PreparationCancelled):
                    await recovery.run(self.settings, approved_mode=4,
                                       require_all_absent=True)
                self.assertEqual(reads.count(address), 1)
                self.assertEqual(self.switch.calls, [])
                self.assertIsNone(self.store.current)
                self.assertEqual(self.manager.suspension_reasons, {"health"})

    async def test_failed_cancel_keeps_checkpoint(self):
        from custom_components.airzone_flexa.power import PreparationCancelled
        recovery = self.setup_real_power()
        original = self.store.save
        async def save(checkpoint, *, expected):
            await original(checkpoint, expected=expected)
            self.now = 60
        async def cancel(**kwargs):
            raise OSError("storage failure")
        self.store.save = save
        self.store.cancel_unstarted = cancel
        with self.assertRaises(OSError):
            await recovery.run(self.settings, approved_mode=4)
        self.assertIsNotNone(self.store.current)
        self.assertTrue(self.manager.suspended)
        self.assertEqual(self.switch.calls, [])


class DegradedRecoveryTests(unittest.IsolatedAsyncioTestCase):
    setup_recovery = DurableTests.setup_recovery

    def setup_degraded(self, stage="minimum"):
        from custom_components.airzone_flexa.power import PowerController
        from custom_components.airzone_flexa.switch_health import SwitchHealth
        recovery = self.setup_recovery(stage)
        self.guard = SwitchHealth(configured=True)
        self.guard.observe_switch(0, "unknown")
        self.journal = self.power
        class UnknownSwitch:
            async def state(self):
                return "unknown"
            async def set_power(self, enabled):
                raise AssertionError("Unexpected electrical command")
        recovery.power = PowerController(self.manager, UnknownSwitch(), self.journal,
            switch_health=self.guard, clock=lambda: 30, sleep=recovery.sleep)
        self.journal.incoherent = False
        async def raw_marker():
            return {"pending": self.journal.flag, "incoherent": self.journal.incoherent, "switch_id": "s"}
        async def mark_incoherent(*, expected, verified):
            assert verified is True and expected == await raw_marker()
            self.journal.flag = False
            self.journal.incoherent = True
        self.journal.raw_marker = raw_marker
        self.journal.mark_incoherent = mark_incoherent
        self.writes = []
        original_write = self.bus.write
        async def write(address, value):
            self.writes.append((address, value))
            await original_write(address, value)
        self.bus.write = write
        self.bus.words[259] = 180
        return recovery

    async def test_restore_final_settings_unknown_switch(self):
        recovery = self.setup_degraded()
        self.assertEqual(await recovery.resume(), [])
        self.assertEqual(self.bus.words[259], 220)
        self.assertIsNone(self.store.current)
        self.assertFalse(self.manager.suspended)
        self.assertFalse(self.guard.can_restart(30))

    async def test_degraded_changed_mode_preserves_checkpoint(self):
        recovery = self.setup_degraded()
        self.bus.words[0] = 1
        with self.assertRaises(RecoveryError):
            await recovery.resume()
        self.assertIsNotNone(self.store.current)
        self.assertEqual(self.bus.words[259], 180)
        self.assertTrue(self.manager.suspended)

    async def test_pending_electrical_evidence_retained(self):
        from custom_components.airzone_flexa.power import PowerError
        recovery = self.setup_degraded("power_started")
        self.journal.flag = True
        async def failed():
            self.manager.suspend(reason="manual")
            raise PowerError("Unconfirmed power restoration")
        recovery.power.recover_interrupted = failed
        self.assertEqual(await asyncio.wait_for(recovery.resume(), 2), [])
        self.assertEqual(self.bus.words[259], 220)
        self.assertIsNone(self.store.current)
        self.assertFalse(self.journal.flag)
        self.assertTrue(self.journal.incoherent)
        self.assertFalse(self.manager.suspended)
        self.assertIn((259, 300), self.writes)
        self.assertFalse(self.guard.can_restart(30))

    async def test_failed_live_validation_keeps_electrical_protection(self):
        from custom_components.airzone_flexa.power import PowerError
        recovery = self.setup_degraded("power_started")
        self.journal.flag = True
        self.bus.words[0] = 1
        async def failed():
            self.manager.suspend(reason="manual")
            raise PowerError("Unconfirmed power restoration")
        recovery.power.recover_interrupted = failed
        with self.assertRaises(RecoveryError):
            await asyncio.wait_for(recovery.resume(), 2)
        self.assertTrue(self.journal.flag)
        self.assertFalse(self.journal.incoherent)
        self.assertIn("manual", self.manager.suspension_reasons)
        self.assertIsNotNone(self.store.current)
        self.assertEqual(self.writes, [])
