import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from custom_components.airzone_flexa.switch_repair import SwitchRepair
from custom_components.airzone_flexa.power import PowerError
from custom_components.airzone_flexa.intervention import Intervention


class SwitchRepairTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = object()
        self.incident = Intervention("switch_changed", "incident")
        self.marker = {"pending": True, "switch_id": "switch.old"}
        self.manager = SimpleNamespace(repair_owner=self.owner)
        self.incidents = SimpleNamespace(current_incident=AsyncMock(return_value=self.incident),
            archive=AsyncMock(), archive_power=AsyncMock(), archived_power=AsyncMock(return_value=None))
        self.journal = SimpleNamespace(switch_id="switch.new", raw_marker=AsyncMock(return_value=self.marker),
            retire_mismatch=AsyncMock())
        self.switch = SimpleNamespace(entity_id="switch.new", state=AsyncMock(side_effect=["off", "on"]),
            set_power=AsyncMock())
        self.verify = AsyncMock(return_value=True)
        self.repair = SwitchRepair(self.manager, self.incidents, self.journal, self.switch, self.verify)

    async def resolve(self, **kwargs):
        return await self.repair.resolve(self.incident, owner=self.owner, **kwargs)

    async def test_new_switch_on_only(self):
        self.assertTrue(await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new"))
        self.switch.set_power.assert_awaited_once_with(True)
        self.journal.retire_mismatch.assert_awaited_once_with(expected=self.marker, verified=True)

    async def test_manual_no_switch_command(self):
        self.assertTrue(await self.resolve(action="power_restored_manually", confirmed=True))
        self.switch.set_power.assert_not_awaited()

    async def test_wrong_switch(self):
        with self.assertRaises(PowerError):
            await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.other")
        self.switch.set_power.assert_not_awaited()

    async def test_archive_failure(self):
        self.incidents.archive_power.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new")
        self.switch.set_power.assert_not_awaited()

    async def test_unconfirmed_controller(self):
        self.verify.return_value = False
        with self.assertRaises(PowerError):
            await self.resolve(action="power_restored_manually", confirmed=True)
        self.journal.retire_mismatch.assert_not_awaited()

    async def test_confirmation_required(self):
        with self.assertRaises(PowerError):
            await self.resolve(action="power_restored_manually", confirmed=1)
        self.verify.assert_not_awaited()

    async def test_already_on(self):
        self.switch.state.side_effect = ["on", "on"]
        self.assertTrue(await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new"))
        self.switch.set_power.assert_not_awaited()

    async def test_switch_not_confirmed(self):
        self.switch.state.side_effect = None
        self.switch.state.return_value = "off"
        self.repair.timeout = .01
        self.repair.poll_interval = .001
        with self.assertRaises(PowerError):
            await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new")
        self.journal.retire_mismatch.assert_not_awaited()

    async def test_delayed_confirmation(self):
        self.switch.state.side_effect = ["off", "unknown", "off", "on"]
        self.repair.sleep = AsyncMock()
        self.assertTrue(await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new"))
        self.switch.set_power.assert_awaited_once_with(True)
        self.assertEqual(self.repair.sleep.await_count, 2)

    async def test_resume_retired_marker(self):
        self.journal.raw_marker.return_value = {"pending": False, "switch_id": "switch.new"}
        self.incidents.archived_power.return_value = self.marker
        self.switch.state.side_effect = ["on", "on"]
        self.assertTrue(await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new"))
        self.switch.set_power.assert_not_awaited()
        self.journal.retire_mismatch.assert_not_awaited()
        self.verify.assert_awaited_once_with(self.owner)

    async def test_retired_without_evidence_refused(self):
        self.journal.raw_marker.return_value = {"pending": False, "switch_id": "switch.new"}
        with self.assertRaises(PowerError):
            await self.resolve(action="power_restored_manually", confirmed=True)
        self.verify.assert_not_awaited()

    async def test_retired_switch_off_no_command(self):
        self.journal.raw_marker.return_value = {"pending": False, "switch_id": "switch.new"}
        self.incidents.archived_power.return_value = self.marker
        with self.assertRaises(PowerError):
            await self.resolve(action="use_new_switch", confirmed=True, approved_switch="switch.new")
        self.switch.set_power.assert_not_awaited()

    async def test_marker_changed_during_verification(self):
        self.journal.raw_marker.side_effect = [self.marker, self.marker, {"pending": True, "switch_id": "switch.other"}]
        with self.assertRaises(PowerError):
            await self.resolve(action="power_restored_manually", confirmed=True)
        self.journal.retire_mismatch.assert_not_awaited()
