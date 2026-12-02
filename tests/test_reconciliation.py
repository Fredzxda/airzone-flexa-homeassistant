import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from custom_components.airzone_flexa.reconciliation import RecoveryInventory, ReconciliationError


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = object()
        self.manager = SimpleNamespace(maintenance_owner=self.owner)
        self.power = SimpleNamespace(pending=AsyncMock(return_value=False))
        self.checkpoints = SimpleNamespace(load=AsyncMock(return_value=None))
        self.legacy = SimpleNamespace(load=AsyncMock(return_value=None))
        self.incidents = SimpleNamespace(current_incident=AsyncMock(return_value=None))
        self.inventory = RecoveryInventory(self.manager, self.power, self.checkpoints,
                                           self.legacy, self.incidents)

    async def inspect(self):
        return await self.inventory.inspect(owner=self.owner)

    async def test_empty(self):
        self.assertTrue(await self.inventory.require_clear(owner=self.owner))

    async def test_power_priority(self):
        self.power.pending.return_value = True
        self.incidents.current_incident.return_value = object()
        self.assertEqual((await self.inspect()).next_action, "restore_power")

    async def test_incident_priority(self):
        self.incidents.current_incident.return_value = object()
        self.checkpoints.load.return_value = object()
        self.assertEqual((await self.inspect()).next_action, "resolve_incident")

    async def test_conflict(self):
        self.checkpoints.load.return_value = object()
        self.legacy.load.return_value = []
        self.assertEqual((await self.inspect()).next_action, "conflicting_settings")
        with self.assertRaises(ReconciliationError):
            await self.inventory.require_clear(owner=self.owner)

    async def test_manual_wait(self):
        self.checkpoints.load.return_value = SimpleNamespace(switch_id=None, stage="prepared")
        self.assertEqual((await self.inspect()).next_action, "await_manual_confirmation")

    async def test_resume_checkpoint(self):
        self.checkpoints.load.return_value = SimpleNamespace(switch_id=None, stage="power_restored")
        self.assertEqual((await self.inspect()).next_action, "resume_checkpoint")

    async def test_legacy(self):
        self.legacy.load.return_value = []
        self.assertEqual((await self.inspect()).next_action, "restore_legacy")

    async def test_unreadable_storage_blocks(self):
        self.power.pending.side_effect = RuntimeError("switch mismatch")
        with self.assertRaises(RuntimeError):
            await self.inventory.require_clear(owner=self.owner)
        self.checkpoints.load.assert_not_awaited()

    async def test_owner_required(self):
        with self.assertRaises(ReconciliationError):
            await self.inventory.inspect(owner=None)
        self.power.pending.assert_not_awaited()

    async def test_invalid_power_marker(self):
        self.power.pending.return_value = None
        with self.assertRaises(ReconciliationError):
            await self.inspect()
