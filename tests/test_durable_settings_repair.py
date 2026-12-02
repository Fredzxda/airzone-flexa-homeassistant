import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.airzone_flexa.incident_store import IncidentStore
from custom_components.airzone_flexa.durable_settings_repair import DurableSettingsRepair
from custom_components.airzone_flexa.repair_settings import RepairError
from custom_components.airzone_flexa.restoration import ZoneSettings


class Storage:
    def __init__(self):
        self.data = None
        self.fail = False

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data):
        if self.fail:
            raise OSError("storage failure")
        self.data = deepcopy(data)


class DurableRepairTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.storage = Storage()
        self.store = IncidentStore(self.storage, controller_id="flexa")
        self.incident = await self.store.open("invalid_settings", {"original": "bad"})
        self.owner = object()
        self.settings = (ZoneSettings(1, 180, 300, 215, 4),)
        self.repair = SimpleNamespace(manager=SimpleNamespace(repair_owner=self.owner),
                                      zones=(1,), restore=AsyncMock(return_value=True))
        self.adapter = DurableSettingsRepair(self.store, self.repair)

    async def run_repair(self, settings=None, mode=4):
        return await self.adapter.restore(self.incident, owner=self.owner,
                                          mode=mode, settings=settings)

    async def test_persist_before_write(self):
        async def restore(settings, *, owner, mode):
            self.assertEqual(await self.store.prepared_settings(self.incident), (mode, settings))
            return True
        self.repair.restore.side_effect = restore
        self.assertTrue(await self.run_repair(self.settings))
        self.assertEqual(await self.store.current_incident(), self.incident)

    async def test_save_failure_prevents_write(self):
        await self.store.archive(self.incident)
        self.storage.fail = True
        with self.assertRaises(OSError):
            await self.run_repair(self.settings)
        self.repair.restore.assert_not_awaited()

    async def test_retry_after_interruption(self):
        self.repair.restore.side_effect = RepairError("interrupted")
        with self.assertRaises(RepairError):
            await self.run_repair(self.settings)
        self.repair.restore.side_effect = None
        self.store = IncidentStore(self.storage, controller_id="flexa")
        self.adapter = DurableSettingsRepair(self.store, self.repair)
        self.assertTrue(await self.run_repair())
        self.repair.restore.assert_awaited_with(self.settings, owner=self.owner, mode=4)

    async def test_no_saved_settings(self):
        with self.assertRaises(RepairError):
            await self.run_repair()
        self.repair.restore.assert_not_awaited()

    async def test_changed_mode_blocks_retry(self):
        await self.run_repair(self.settings)
        self.repair.restore.reset_mock()
        with self.assertRaises(RepairError):
            await self.run_repair(mode=1)
        self.repair.restore.assert_not_awaited()

    async def test_revoked_owner(self):
        self.repair.manager.repair_owner = None
        with self.assertRaises(RepairError):
            await self.run_repair(self.settings)
        self.repair.restore.assert_not_awaited()

    async def test_unconfirmed_result_retains_incident(self):
        self.repair.restore.return_value = False
        with self.assertRaises(RepairError):
            await self.run_repair(self.settings)
        self.assertEqual(await self.store.current_incident(), self.incident)
        self.assertEqual(await self.store.prepared_settings(self.incident), (4, self.settings))

    async def test_stale_incident(self):
        await self.store.archive(self.incident)
        await self.store.clear(self.incident, verified=True)
        await self.store.open("invalid_settings", {})
        with self.assertRaises(RepairError):
            await self.run_repair(self.settings)
        self.repair.restore.assert_not_awaited()
