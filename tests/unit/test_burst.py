import unittest

from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.poller import Poller
from custom_components.airzone_flexa.read_mode import DEFAULT_READ_MODE


class Bus:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.presence = 1
        self.words = (4, 180, 300, 215, 0, 0, 0, 0, 0, 0, 172)
        self.failed_addresses = set()

    async def read(self, address):
        self.calls.append((address, 1))
        return self.presence if address == 9 else 4

    async def read_burst(self, address, count):
        self.calls.append((address, count))
        if self.fail or address in self.failed_addresses:
            raise TransportError("offline")
        return self.words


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

    async def test_quick_retry_is_bounded_and_keeps_confirmed_timestamp(self):
        bus = Bus()
        manager = CommandManager(bus)
        poller = Poller(manager, (1,), read_mode=DEFAULT_READ_MODE)
        for _ in range(3):
            await poller.step()
        confirmed = poller.last_good[259]
        bus.fail = True
        poller.due[256] = 0
        await poller.step()
        self.assertEqual(poller.last_good[259], confirmed)
        self.assertIsNone(poller.samples[259].value)
        self.assertAlmostEqual(poller.due[256] - poller.samples[259].timestamp, 2)
        self.assertIn(256, poller.quick_retry)
        poller.due[256] = 0
        await poller.step()
        self.assertEqual(poller.last_good[259], confirmed)
        self.assertNotIn(256, poller.quick_retry)
        self.assertAlmostEqual(poller.due[256] - poller.samples[259].timestamp, 30)
        self.assertEqual(manager.statistics.snapshot()["operations"]["read_burst.error"], 2)
        bus.fail = False
        poller.due[256] = 0
        await poller.step()
        self.assertGreater(poller.last_good[259].timestamp, confirmed.timestamp)
        self.assertEqual(manager.statistics.snapshot()["operations"]["read_burst.success"], 2)

    async def test_suspension_blocks_burst(self):
        bus = Bus()
        manager = CommandManager(bus)
        manager.suspend()
        result = await manager.execute(256, count=11)
        self.assertEqual(result.status, "suspended")
        self.assertEqual(bus.calls, [])

    async def test_invalid_responses_are_rejected(self):
        for words in ((4,) * 10, (4,) * 12, (4,) * 10 + (-1,),
                      (4,) * 10 + (65536,), (4,) * 10 + (1.5,),
                      (4,) * 10 + (True,)):
            with self.subTest(words=words):
                bus = Bus()
                bus.words = words
                manager = CommandManager(bus)
                result = await manager.execute(256, count=11, max_attempts=1)
                self.assertEqual(result.status, "expired")
                self.assertIsNone(result.value)
                self.assertEqual(bus.calls, [(256, 11)])

    async def test_sparse_zones_one_request_each(self):
        bus = Bus()
        bus.presence = 33
        poller = Poller(CommandManager(bus), (1, 2, 6), read_mode=DEFAULT_READ_MODE)
        for _ in range(8):
            await poller.step()
        self.assertEqual(bus.calls, [(9, 1), (0, 1), (256, 11), (1536, 11)])
        self.assertEqual(poller.snapshot()[1546].value, 172)
        self.assertNotIn(515, poller.snapshot())

    async def test_failure_isolated_to_one_zone(self):
        bus = Bus()
        bus.presence = 3
        bus.failed_addresses.add(256)
        poller = Poller(CommandManager(bus), (1, 2), read_mode=DEFAULT_READ_MODE)
        for _ in range(5):
            await poller.step()
        self.assertIsNone(poller.snapshot()[259].value)
        self.assertEqual(poller.snapshot()[515].value, 215)
        self.assertEqual(bus.calls, [(9, 1), (0, 1), (256, 11), (512, 11)])

    async def test_absent_zone_invalidates_block(self):
        bus = Bus()
        bus.presence = 3
        poller = Poller(CommandManager(bus), (1, 2), read_mode=DEFAULT_READ_MODE)
        for _ in range(4):
            await poller.step()
        bus.presence = 1
        poller.next_health = 0
        await poller.step()
        for offset in (0, 1, 2, 3, 10):
            self.assertNotIn(512 + offset, poller.snapshot())
        self.assertEqual(poller.snapshot()[259].value, 215)

    async def test_unit_mode_remains_available(self):
        bus = Bus()
        poller = Poller(CommandManager(bus), (1,), read_mode="unit")
        for _ in range(8):
            await poller.step()
        self.assertEqual(bus.calls, [(a, 1) for a in (9, 0, 256, 257, 258, 259, 266)])

    async def test_invalid_burst_requests_never_reach_bus(self):
        bus = Bus()
        manager = CommandManager(bus)
        for kwargs in ({"count": 0}, {"count": 126}, {"count": 11, "value": 4},
                       {"count": 11, "health_probe": True},
                       {"count": 11, "presence_mask": 1}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    await manager.execute(256, **kwargs)
        self.assertEqual(bus.calls, [])

    async def test_burst_recovery_waits_for_next_due(self):
        bus = Bus()
        bus.fail = True
        poller = Poller(CommandManager(bus), (1,), read_mode=DEFAULT_READ_MODE)
        for _ in range(3):
            await poller.step()
        bus.fail = False
        await poller.step()
        self.assertEqual(len(bus.calls), 3)
        poller.due[256] = 0
        await poller.step()
        self.assertEqual(bus.calls[-1], (256, 11))
        self.assertEqual(poller.snapshot()[259].value, 215)
