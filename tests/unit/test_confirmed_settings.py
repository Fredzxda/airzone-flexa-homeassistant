import unittest
from custom_components.airzone_flexa.confirmed_settings import ConfirmedSettings
from custom_components.airzone_flexa.command_manager import CommandManager


class Bus:
    def __init__(self):
        self.words = {0: 4, 256: 4, 257: 180, 258: 300, 259: 220}
    async def read(self, address):
        return self.words[address]
    async def write(self, address, value):
        self.words[address] = value


class ConfirmedTests(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip_and_maintenance_exclusion(self):
        cache = ConfirmedSettings([1], clock=lambda: 100)
        bus = Bus()
        manager = CommandManager(bus, confirmed_settings=cache)
        for address in bus.words:
            await manager.execute(address)
        await manager.execute(259, value=230)
        owner = manager.begin_maintenance()
        await manager.execute(259, value=300, owner=owner)
        manager.end_maintenance(owner, resolved=False)
        restored = ConfirmedSettings([1], clock=lambda: 101)
        restored.restore(cache.export())
        mode, zones = restored.snapshot(max_age=10)
        self.assertEqual(mode, 4)
        self.assertEqual(zones[0].target, 230)

    async def test_incomplete_and_stale_refused(self):
        cache = ConfirmedSettings([1], clock=lambda: 100)
        with self.assertRaises(ValueError):
            cache.snapshot(max_age=10)
        for address, value in Bus().words.items():
            cache.record(address, value)
        cache.clock = lambda: 111
        with self.assertRaises(ValueError):
            cache.snapshot(max_age=10)

    async def test_configuration_mismatch_refused(self):
        cache = ConfirmedSettings([1])
        with self.assertRaises(ValueError):
            ConfirmedSettings([1, 6]).restore(cache.export())

    async def test_failed_read_does_not_replace_confirmed(self):
        cache = ConfirmedSettings([1], clock=lambda: 100)
        cache.record(259, 220)
        cache.record(259, None)
        self.assertEqual(cache.export()["values"]["259"], [220, 100])
