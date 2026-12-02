import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from custom_components.airzone_flexa.durable_recovery import DurableRecovery
from custom_components.airzone_flexa.recovery import RecoveryError
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint
from custom_components.airzone_flexa.restoration import ZoneSettings


class ManualRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = (ZoneSettings(1, 180, 300, 215, 4),)
        self.saved = None
        self.owner = object()
        self.manager = SimpleNamespace(begin_maintenance=Mock(return_value=self.owner),
            drain=AsyncMock(), end_maintenance=Mock())
        async def save(value, *, expected):
            self.assertEqual(self.saved, expected)
            self.saved = value
        async def load():
            return self.saved
        self.store = SimpleNamespace(load=load, save=save)
        self.journal = SimpleNamespace(pending=AsyncMock(return_value=False))
        executor = SimpleNamespace(journal=SimpleNamespace(load=AsyncMock(return_value=None)))
        self.recovery = DurableRecovery(self.manager, None, executor, (1,),
            self.store, self.journal, controller_id="flexa", switch_id=None)
        self.recovery._wait = AsyncMock()
        self.recovery.validate = AsyncMock()
        self.recovery.registers.run = AsyncMock(return_value=[])

    async def test_optional_switch_checkpoint(self):
        checkpoint = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        self.assertIsNone(checkpoint.switch_id)
        self.assertEqual(RecoveryCheckpoint.restore(checkpoint.export(),
            controller_id="flexa", switch_id=None, zones=(1,)), checkpoint)
        self.recovery.registers.run.assert_not_awaited()

    async def test_automatic_cycle_refused(self):
        with self.assertRaises(RecoveryError):
            await self.recovery.run(self.settings, approved_mode=4)
        self.assertIsNone(self.saved)

    async def test_resume_requires_confirmation(self):
        await self.recovery.prepare_manual(self.settings, approved_mode=4)
        with self.assertRaises(RecoveryError):
            await self.recovery.resume()
        self.recovery.registers.run.assert_not_awaited()
        self.assertEqual(self.saved.stage, "prepared")

    async def test_confirm_then_restore(self):
        checkpoint = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        self.assertEqual(await self.recovery.confirm_manual(checkpoint=checkpoint, confirmed=True), [])
        self.assertEqual(self.saved.stage, "power_restored")
        self.recovery.registers.run.assert_awaited_once_with(self.saved, owner=self.owner)

    async def test_unconfirmed_or_missing_zones(self):
        checkpoint = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        with self.assertRaises(RecoveryError):
            await self.recovery.confirm_manual(checkpoint=checkpoint)
        self.recovery.validate.side_effect = RecoveryError("Missing zones")
        with self.assertRaises(RecoveryError):
            await self.recovery.confirm_manual(checkpoint=checkpoint, confirmed=True)
        self.assertEqual(self.saved.stage, "prepared")
        self.recovery.registers.run.assert_not_awaited()

    async def test_pending_power_obligation_blocks(self):
        checkpoint = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        self.journal.pending.return_value = True
        with self.assertRaises(RecoveryError):
            await self.recovery.confirm_manual(checkpoint=checkpoint, confirmed=True)
        self.recovery.registers.run.assert_not_awaited()

    async def test_resume_after_confirmation(self):
        checkpoint = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        await self.recovery.confirm_manual(checkpoint=checkpoint, confirmed=True)
        self.recovery.registers.run.reset_mock()
        await self.recovery.resume()
        self.recovery.registers.run.assert_awaited_once_with(self.saved, owner=self.owner)

    async def test_old_confirmation_rejected_for_identical_new_recovery(self):
        old = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        self.saved = None
        new = await self.recovery.prepare_manual(self.settings, approved_mode=4)
        self.assertNotEqual(old.recovery_id, new.recovery_id)
        with self.assertRaises(RecoveryError):
            await self.recovery.confirm_manual(checkpoint=old, confirmed=True)
        self.recovery.registers.run.assert_not_awaited()
        self.assertEqual(self.saved, new)
        self.assertEqual(await self.recovery.confirm_manual(checkpoint=new, confirmed=True), [])
