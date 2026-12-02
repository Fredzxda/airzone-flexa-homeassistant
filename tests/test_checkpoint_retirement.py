import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from custom_components.airzone_flexa.checkpoint_retirement import CheckpointRetirement
from custom_components.airzone_flexa.repair_settings import RepairError
from custom_components.airzone_flexa.intervention import Intervention
from custom_components.airzone_flexa.restoration import ZoneSettings


class RetirementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = object()
        self.incident = Intervention("invalid_settings", "incident")
        self.settings = (ZoneSettings(1, 180, 300, 215, 4),)
        self.raw = {"invalid": "original"}
        self.incidents = SimpleNamespace(current_incident=AsyncMock(return_value=self.incident),
            prepared_settings=AsyncMock(return_value=(4, self.settings)),
            archive=AsyncMock(), archive_checkpoint=AsyncMock())
        self.checkpoints = SimpleNamespace(raw_checkpoint=AsyncMock(side_effect=[self.raw, None]),
            retire_repaired=AsyncMock())
        self.power = SimpleNamespace(pending=AsyncMock(return_value=False))
        self.legacy = SimpleNamespace(load=AsyncMock(return_value=None))
        self.repair = SimpleNamespace(manager=SimpleNamespace(repair_owner=self.owner),
            read_live=AsyncMock(return_value=self.settings))
        self.retirement = CheckpointRetirement(self.incidents, self.checkpoints,
            self.power, self.legacy, self.repair)

    async def retire(self):
        return await self.retirement.retire(self.incident, owner=self.owner)

    async def test_archive_before_retirement(self):
        async def verify_archive(**kwargs):
            self.incidents.archive_checkpoint.assert_awaited_once_with(self.incident, self.raw)
            self.repair.read_live.assert_awaited_once()
        self.checkpoints.retire_repaired.side_effect = verify_archive
        self.assertTrue(await self.retire())
        self.checkpoints.retire_repaired.assert_awaited_once_with(expected=self.raw, verified=True)

    async def test_archive_failure(self):
        self.incidents.archive_checkpoint.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.retire()
        self.checkpoints.retire_repaired.assert_not_awaited()

    async def test_live_mismatch(self):
        self.repair.read_live.return_value = (ZoneSettings(1, 180, 300, 300, 4),)
        with self.assertRaises(RepairError):
            await self.retire()
        self.checkpoints.retire_repaired.assert_not_awaited()

    async def test_legacy_blocks(self):
        self.legacy.load.return_value = []
        with self.assertRaises(RepairError):
            await self.retire()
        self.checkpoints.retire_repaired.assert_not_awaited()

    async def test_power_blocks(self):
        self.power.pending.return_value = True
        with self.assertRaises(RepairError):
            await self.retire()
        self.checkpoints.retire_repaired.assert_not_awaited()

    async def test_resume_after_retirement(self):
        self.checkpoints.raw_checkpoint.side_effect = [None, None]
        self.assertTrue(await self.retire())
        self.checkpoints.retire_repaired.assert_not_awaited()

    async def test_changed_approval_blocks(self):
        self.incidents.prepared_settings.side_effect = [(4, self.settings), (1, self.settings)]
        with self.assertRaises(RepairError):
            await self.retire()
        self.checkpoints.retire_repaired.assert_not_awaited()
