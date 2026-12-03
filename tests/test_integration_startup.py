"""Real recovery components, simulated physical bus and storage boundaries."""
import asyncio
import unittest
from types import SimpleNamespace
from test_durable_recovery import Bus, Store
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.durable_startup import DurableStartup
from custom_components.airzone_flexa.power import PowerController
from custom_components.airzone_flexa.switch_health import SwitchHealth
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
        self.power = PowerController(self.manager, self.switch, self.journal,
            switch_health=self.guard, clock=lambda: 30, sleep=sleep)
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
