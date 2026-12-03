import unittest
import asyncio
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.recovery import RecoveryError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings


class Bus:
    def __init__(self):
        self.words = {0: 4, 9: 1, 256: 4, 257: 180, 258: 300, 259: 220}
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        self.words[address] = value


class Store:
    def __init__(self, current=None):
        self.current = current
    async def load(self):
        return self.current
    async def save(self, checkpoint, *, expected):
        assert self.current == expected
        self.current = checkpoint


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

    async def test_changed_mode_blocks(self):
        recovery = self.setup_recovery("minimum")
        self.bus.words[0] = 0
        with self.assertRaisesRegex(RecoveryError, "Operating mode changed"):
            await recovery.resume()
        self.assertEqual(self.store.current.stage, "minimum")
        self.assertTrue(self.manager.suspended)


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
