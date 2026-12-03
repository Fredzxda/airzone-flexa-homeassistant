"""Real recovery components, simulated physical bus and storage boundaries."""
import asyncio
import unittest
from types import SimpleNamespace
from tests.fixtures.recovery import Bus, Store
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.durable_startup import DurableStartup
from custom_components.airzone_flexa.power import PowerController
from custom_components.airzone_flexa.switch_health import SwitchHealth
from custom_components.airzone_flexa.switch_reconciliation import SwitchReconciliation
from custom_components.airzone_flexa.power import PowerError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings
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
