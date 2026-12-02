import unittest

from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.poller import Poller
from custom_components.airzone_flexa.read_mode import DEFAULT_READ_MODE


class Bus:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def read(self, address):
        self.calls.append((address, 1))
        return 1 if address == 9 else 4

    async def read_burst(self, address, count):
        self.calls.append((address, count))
        if self.fail:
            raise TransportError("offline")
        return (4, 180, 300, 215, 0, 0, 0, 0, 0, 0, 172)


class BurstTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_strategy_and_one_block(self):
        bus = Bus()
        manager = CommandManager(bus)
        poller = Poller(manager, (1,), read_mode=DEFAULT_READ_MODE)
        for _ in range(3):
            await poller.step()
        self.assertEqual(bus.calls, [(9, 1), (0, 1), (256, 11)])
        self.assertEqual(poller.snapshot()[259].value, 215)
        self.assertEqual(poller.snapshot()[266].value, 172)
        self.assertEqual(manager.statistics.snapshot()["operations"]["read_burst.success"], 1)

    async def test_failure_no_fallback(self):
        bus = Bus()
        poller = Poller(CommandManager(bus), (1,), read_mode=DEFAULT_READ_MODE)
        for _ in range(3):
            await poller.step()
        bus.fail = True
        poller.due[256] = 0
        await poller.step()
        await poller.step()
        self.assertEqual(bus.calls, [(9, 1), (0, 1), (256, 11), (256, 11)])
        self.assertIsNone(poller.snapshot()[259].value)
        self.assertIsNone(poller.snapshot()[266].value)

    async def test_suspension_blocks_burst(self):
        bus = Bus()
        manager = CommandManager(bus)
        manager.suspend()
        result = await manager.execute(256, count=11)
        self.assertEqual(result.status, "suspended")
        self.assertEqual(bus.calls, [])
