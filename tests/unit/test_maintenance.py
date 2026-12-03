import unittest
import asyncio
from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.maintenance import MaintenanceExecutor
from custom_components.airzone_flexa.restoration import ZoneSettings


class Bus:
    def __init__(self):
        self.words = {9: 3, 256: 0, 259: 220, 512: 0, 515: 230}
        self.fail = False

    async def read(self, address):
        if self.fail and address == 515:
            raise TransportError("absent")
        return self.words[address]

    async def write(self, address, value):
        self.words[address] = value


class Journal:
    data = None
    async def load(self):
        return self.data
    async def save(self, data):
        self.data = data


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_blocks_ordinary_and_probe(self):
        manager = CommandManager(Bus())
        owner = manager.begin_maintenance()
        self.assertEqual((await manager.execute(9, health_probe=True)).status, "suspended")
        self.assertEqual((await manager.execute(259, value=300)).status, "suspended")
        self.assertEqual((await manager.execute(9, owner=owner)).status, "confirmed")
        manager.end_maintenance(owner, resolved=True)

    async def test_restore_and_retry(self):
        bus = Bus()
        manager = CommandManager(bus)
        journal = Journal()
        executor = MaintenanceExecutor(manager, journal, rounds=1,
                                       sleep=lambda _: asyncio.sleep(0))
        settings = (ZoneSettings(1, 180, 300, 220, 0),
                    ZoneSettings(2, 180, 300, 230, 0))
        bus.fail = True
        stage, failures = await executor.run(settings)
        self.assertTrue(stage)
        self.assertTrue(failures)
        self.assertEqual(bus.words[259], 220)
        self.assertIsNotNone(journal.data)
        self.assertTrue(manager.suspended)
        bus.fail = False
        stage, failures = await executor.run(settings, retry_only=True)
        self.assertFalse(failures)
        self.assertIsNone(journal.data)
        self.assertFalse(manager.suspended)
        self.assertEqual(bus.words[515], 230)
