import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.switch_health import SwitchHealth
from custom_components.airzone_flexa.durable_startup import DurableStartup
from custom_components.airzone_flexa.power import PowerError


class StartupTests(unittest.IsolatedAsyncioTestCase):
    def setup_case(self, stage=None, *, pending=False, incoherent=False):
        self.manager = CommandManager(object())
        self.guard = SwitchHealth(configured=True)
        self.guard.observe_switch(0, "on")
        self.guard.observe_probe(15, confirmed=True)
        self.guard.observe_probe(30, confirmed=True)
        self.guard.tick(30, obligations_clear=True)
        self.marker = {"pending": pending, "incoherent": incoherent, "switch_id": "switch.flexa"}
        self.journal = SimpleNamespace(switch_id="switch.flexa",
            raw_marker=AsyncMock(side_effect=lambda: dict(self.marker)),
            pending=AsyncMock(side_effect=lambda: self.marker["pending"]))
        async def restore():
            self.marker["pending"] = False
        self.power = SimpleNamespace(switch_health=self.guard, clock=lambda: 30,
            recover_interrupted=AsyncMock(side_effect=restore))
        self.recovery = SimpleNamespace(resume=AsyncMock(return_value=[]), resume_after_unconfirmed_power=AsyncMock(return_value=[]))
        self.checkpoints = SimpleNamespace(load=AsyncMock(return_value=None if stage is None else
            SimpleNamespace(stage=stage, switch_id="switch.flexa")))
        self.legacy = SimpleNamespace(load=AsyncMock(return_value=None))
        self.incidents = SimpleNamespace(current_incident=AsyncMock(return_value=None))
        return DurableStartup(self.manager, self.power, self.journal, self.recovery,
            self.checkpoints, self.legacy, self.incidents)

    async def test_normal_requires_fresh_evidence(self):
        startup = self.setup_case()
        self.assertEqual(await startup.run(), "normal")
        self.assertFalse(self.manager.suspended)
        self.assertFalse(self.guard.can_restart(30))
        self.power.recover_interrupted.assert_not_awaited()

    async def test_incoherence_survives_startup(self):
        startup = self.setup_case(incoherent=True)
        self.assertEqual(await startup.run(), "degraded")
        self.assertTrue(self.guard.persisted_incoherence)
        self.assertFalse(self.manager.suspended)

    async def test_prepared_never_resumes_cut(self):
        startup = self.setup_case("prepared")
        self.assertEqual(await startup.run(), "interrupted_preparation")
        self.recovery.resume.assert_not_awaited()
        self.assertTrue(self.manager.suspended)

    async def test_pending_restored_before_checkpoint(self):
        startup = self.setup_case("power_started", pending=True)
        async def load():
            self.power.recover_interrupted.assert_awaited_once()
            return SimpleNamespace(stage="power_started", switch_id="switch.flexa")
        self.checkpoints.load.side_effect = load
        self.assertEqual(await startup.run(), "normal")
        self.recovery.resume.assert_awaited_once()

    async def test_corrupt_settings_after_power_restore(self):
        startup = self.setup_case(pending=True)
        self.checkpoints.load.side_effect = ValueError("corrupt")
        with self.assertRaises(ValueError):
            await startup.run()
        self.power.recover_interrupted.assert_awaited_once()
        self.assertTrue(self.manager.suspended)

    async def test_failed_power_keeps_startup_block(self):
        startup = self.setup_case("power_started", pending=True)
        self.power.recover_interrupted.side_effect = RuntimeError("unconfirmed")
        self.assertEqual(await startup.run(), "power_recovery_required")
        self.assertTrue(self.manager.suspended)
        self.recovery.resume.assert_not_awaited()

    async def test_conflicting_settings_block(self):
        startup = self.setup_case("minimum")
        self.legacy.load.return_value = [{"zone": 1}]
        self.assertEqual(await startup.run(), "conflicting_settings")
        self.recovery.resume.assert_not_awaited()
        self.assertTrue(self.manager.suspended)

    async def test_unconfirmed_power_handoff(self):
        startup = self.setup_case("power_started", pending=True)
        self.power.recover_interrupted.side_effect = PowerError("unconfirmed")
        self.assertEqual(await startup.run(), "degraded")
        self.recovery.resume_after_unconfirmed_power.assert_awaited_once_with(expected=self.checkpoints.load.return_value)
        self.recovery.resume.assert_not_awaited()

    async def test_unconfirmed_power_without_checkpoint(self):
        startup = self.setup_case(pending=True)
        self.power.recover_interrupted.side_effect = PowerError("unconfirmed")
        self.assertEqual(await startup.run(), "power_recovery_required")
        self.recovery.resume_after_unconfirmed_power.assert_not_awaited()

    async def test_unconfirmed_power_conflicting_settings(self):
        startup = self.setup_case("power_started", pending=True)
        self.power.recover_interrupted.side_effect = PowerError("unconfirmed")
        self.legacy.load.return_value = [{"zone": 1}]
        self.assertEqual(await startup.run(), "conflicting_settings")
        self.recovery.resume_after_unconfirmed_power.assert_not_awaited()

    async def test_unconfirmed_power_prepared(self):
        startup = self.setup_case("prepared", pending=True)
        self.power.recover_interrupted.side_effect = PowerError("unconfirmed")
        self.assertEqual(await startup.run(), "power_recovery_required")
        self.recovery.resume_after_unconfirmed_power.assert_not_awaited()

    async def test_unconfirmed_power_failed_settings(self):
        startup = self.setup_case("power_started", pending=True)
        self.power.recover_interrupted.side_effect = PowerError("unconfirmed")
        self.recovery.resume_after_unconfirmed_power.return_value = [object()]
        self.assertEqual(await startup.run(), "settings_recovery_required")
        self.assertTrue(self.manager.suspended)

    async def test_retry_after_register_failure_no_power_command(self):
        startup = self.setup_case("minimum", incoherent=True)
        self.recovery.resume.return_value = [object()]
        self.assertEqual(await startup.run(), "settings_recovery_required")
        self.manager.suspend(reason="manual")
        async def resume():
            self.assertNotIn("manual", self.manager.suspension_reasons)
            self.assertIn("maintenance", self.manager.suspension_reasons)
            self.manager.resume(reason="maintenance")
            return []
        self.recovery.resume.side_effect = resume
        self.assertEqual(await startup.retry(), "degraded")
        self.power.recover_interrupted.assert_not_awaited()
        self.assertFalse(self.manager.suspended)

    async def test_retry_pending_power_only_restores(self):
        startup = self.setup_case("power_started", pending=True)
        self.power.recover_interrupted.side_effect = RuntimeError("unconfirmed")
        self.assertEqual(await startup.run(), "power_recovery_required")
        async def restore():
            self.marker["pending"] = False
        self.power.recover_interrupted.side_effect = restore
        self.assertEqual(await startup.retry(), "normal")
        self.assertEqual(self.power.recover_interrupted.await_count, 2)
        self.recovery.resume.assert_awaited_once()

    async def test_retry_without_block_refused(self):
        startup = self.setup_case()
        with self.assertRaises(RuntimeError):
            await startup.retry()
        self.journal.raw_marker.assert_not_awaited()

    async def test_retry_does_not_clear_unrelated_manual_block(self):
        startup = self.setup_case("minimum")
        self.manager.suspend(reason="startup")
        self.manager.suspend(reason="manual")
        self.assertEqual(await startup.retry(), "power_recovery_required")
        self.recovery.resume.assert_not_awaited()

    async def test_retry_active_owner_refused(self):
        startup = self.setup_case()
        self.manager.begin_maintenance()
        self.manager.suspend(reason="startup")
        with self.assertRaises(RuntimeError):
            await startup.retry()
        self.journal.raw_marker.assert_not_awaited()

    async def test_mismatched_pending_switch_requires_intervention(self):
        startup = self.setup_case(pending=True)
        self.marker["switch_id"] = "switch.old"
        self.journal.pending.side_effect = RuntimeError("Wrong switch")
        self.assertEqual(await startup.run(), "switch_intervention")
        self.journal.pending.assert_not_awaited()
        self.power.recover_interrupted.assert_not_awaited()
        self.checkpoints.load.assert_not_awaited()
        self.assertTrue(self.manager.suspended)

    async def test_successful_on_without_cleared_marker_blocks_settings(self):
        startup = self.setup_case("power_started", pending=True)
        self.power.recover_interrupted.side_effect = None
        self.assertEqual(await startup.run(), "power_recovery_required")
        self.checkpoints.load.assert_not_awaited()
        self.recovery.resume.assert_not_awaited()
        self.assertTrue(self.manager.suspended)
