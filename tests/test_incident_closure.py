import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from custom_components.airzone_flexa.incident_closure import SettingsIncidentClosure
from custom_components.airzone_flexa.intervention import Intervention
from custom_components.airzone_flexa.repair_settings import RepairError
from custom_components.airzone_flexa.reconciliation import Obligations
from custom_components.airzone_flexa.restoration import ZoneSettings


class ClosureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = object()
        self.incident = Intervention("invalid_settings", "incident")
        self.settings = (ZoneSettings(1, 180, 300, 215, 4),)
        self.incidents = SimpleNamespace(current_incident=AsyncMock(return_value=self.incident),
            prepared_settings=AsyncMock(return_value=(4, self.settings)), clear=AsyncMock())
        self.legacy = SimpleNamespace(retire=AsyncMock(return_value=True))
        self.checkpoint = SimpleNamespace(retire=AsyncMock(return_value=True))
        self.inventory = SimpleNamespace(inspect=AsyncMock(return_value=Obligations(False, None, None, self.incident)))
        self.repair = SimpleNamespace(manager=SimpleNamespace(repair_owner=self.owner),
            read_live=AsyncMock(return_value=self.settings))
        self.closure = SettingsIncidentClosure(self.incidents, self.legacy, self.checkpoint,
            self.inventory, self.repair)

    async def close(self):
        return await self.closure.close(self.incident, owner=self.owner)

    async def test_order_and_success(self):
        async def checkpoint(incident, *, owner):
            self.assertEqual(incident, self.incident)
            self.assertIs(owner, self.owner)
            self.legacy.retire.assert_awaited_once_with(incident, owner=owner)
            return True
        async def clear(*args, **kwargs):
            self.checkpoint.retire.assert_awaited_once()
            self.repair.read_live.assert_awaited_once()
            self.inventory.inspect.assert_awaited_once()
        self.checkpoint.retire.side_effect = checkpoint
        self.incidents.clear.side_effect = clear
        self.assertTrue(await self.close())
        self.incidents.clear.assert_awaited_once_with(self.incident, verified=True)

    async def test_legacy_failure(self):
        self.legacy.retire.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.close()
        self.checkpoint.retire.assert_not_awaited()
        self.incidents.clear.assert_not_awaited()

    async def test_checkpoint_failure_and_retry(self):
        self.checkpoint.retire.side_effect = [OSError(), True]
        with self.assertRaises(OSError):
            await self.close()
        self.incidents.clear.assert_not_awaited()
        self.assertTrue(await self.close())

    async def test_live_mismatch(self):
        self.repair.read_live.return_value = (ZoneSettings(1, 180, 300, 300, 4),)
        with self.assertRaises(RepairError):
            await self.close()
        self.incidents.clear.assert_not_awaited()

    async def test_remaining_obligations(self):
        for obligations in (Obligations(True, None, None, self.incident),
                            Obligations(False, object(), None, self.incident),
                            Obligations(False, None, [], self.incident),
                            Obligations(False, None, None, None)):
            self.inventory.inspect.return_value = obligations
            with self.assertRaises(RepairError):
                await self.close()
        self.incidents.clear.assert_not_awaited()

    async def test_changed_approval(self):
        self.incidents.prepared_settings.side_effect = [(4, self.settings), (1, self.settings)]
        with self.assertRaises(RepairError):
            await self.close()
        self.incidents.clear.assert_not_awaited()

    async def test_unconfirmed_retirement(self):
        self.legacy.retire.return_value = False
        with self.assertRaises(RepairError):
            await self.close()
        self.incidents.clear.assert_not_awaited()

    async def test_clear_failure_propagates(self):
        self.incidents.clear.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.close()

    async def test_stale_incident(self):
        self.incidents.current_incident.return_value = None
        with self.assertRaises(RepairError):
            await self.close()
        self.legacy.retire.assert_not_awaited()
