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

    async def test_four_zone_transaction_budget(self):
        class CountingBus(Bus):
            def __init__(self):
                super().__init__()
                self.reads = 0
                self.words[9] = 15
                for zone in range(1, 5):
                    self.words.update({zone*256:6, zone*256+1:180,
                                       zone*256+2:300, zone*256+3:300})
            async def read(self, address):
                self.reads += 1
                return await super().read(address)
        bus = CountingBus()
        manager = CommandManager(bus)
        manager.suspend(reason="intervention")
        owner = manager.begin_repair()
        async def verify():
            return True
        repair = SettingsRepair(manager, (1,2,3,4), verify)
        settings = tuple(ZoneSettings(z,180,300,220,1) for z in range(1,5))
        await repair.restore(settings, owner=owner, mode=4)
        self.assertEqual(len(bus.writes), 8)
        self.assertEqual(bus.reads + len(bus.writes), 118)
        bus.reads = 0
        bus.writes.clear()
        await repair.restore(settings, owner=owner, mode=4)
        self.assertEqual(bus.writes, [])
        self.assertEqual(bus.reads, 102)

    async def test_limit_change_during_repair_stops_next_target(self):
        bus = self.bus
        bus.words.update({9:3, 512:6, 513:180, 514:300, 515:300})
        original_write = bus.write
        async def change_limit(address, value):
            await original_write(address, value)
            if address == 259:
                bus.words[513] = 190
        bus.write = change_limit
        async def verify():
            return True
        repair = SettingsRepair(self.manager, (1,2), verify)
        settings = self.settings + (ZoneSettings(2,180,300,220,1),)
        with self.assertRaises(RepairError):
            await repair.restore(settings, owner=self.owner, mode=4)
        self.assertEqual(bus.writes, [(259,220)])
