import unittest
from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.repair_settings import SettingsRepair, RepairError
from custom_components.airzone_flexa.restoration import ZoneSettings


class Bus:
    def __init__(self):
        self.words = {0:4, 9:1, 256:6, 257:180, 258:300, 259:300}
        self.writes = []
        self.fail = False
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        if self.fail and address == 256:
            raise TransportError("offline")
        self.writes.append((address, value))
        self.words[address] = value


class RepairSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bus = Bus()
        self.manager = CommandManager(self.bus)
        self.manager.suspend(reason="intervention")
        self.owner = self.manager.begin_repair()
        self.power = True
        async def verify():
            return self.power
        self.repair = SettingsRepair(self.manager, (1,), verify)
        self.settings = (ZoneSettings(1, 180, 300, 220, 1),)

    async def test_only_final_values_and_preserved_bits(self):
        self.assertTrue(await self.repair.restore(self.settings, owner=self.owner, mode=4))
        self.assertEqual(self.bus.writes, [(259,220), (256,3)])
        self.assertTrue(self.manager.suspended)

    async def test_partial_failure_retry(self):
        self.bus.fail = True
        with self.assertRaises(RepairError):
            await self.repair.restore(self.settings, owner=self.owner, mode=4)
        self.bus.fail = False
        await self.repair.restore(self.settings, owner=self.owner, mode=4)
        self.assertEqual(self.bus.writes, [(259,220), (256,3)])

    async def test_preconditions(self):
        for address, bad in ((9,0), (0,1), (257,190)):
            original = self.bus.words[address]
            self.bus.words[address] = bad
            with self.assertRaises(RepairError):
                await self.repair.restore(self.settings, owner=self.owner, mode=4)
            self.bus.words[address] = original
        self.power = False
        with self.assertRaises(RepairError):
            await self.repair.restore(self.settings, owner=self.owner, mode=4)
        self.assertEqual(self.bus.writes, [])

    async def test_live_read_no_writes(self):
        live = await self.repair.read_live(owner=self.owner, mode=4)
        self.assertEqual(live, (ZoneSettings(1,180,300,300,6),))
        self.assertEqual(self.bus.writes, [])

    async def test_incomplete_settings(self):
        with self.assertRaises(ValueError):
            await self.repair.restore((), owner=self.owner, mode=4)
        self.assertEqual(self.bus.writes, [])
