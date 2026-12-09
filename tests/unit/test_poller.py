import unittest

from custom_components.airzone_flexa.command_manager import CommandManager, TransportError
from custom_components.airzone_flexa.poller import Poller


class Transport:
    def __init__(self):
        self.presence = 33
        self.reads = []

    async def read(self, address):
        self.reads.append(address)
        if address == 9:
            if self.presence is None:
                raise TransportError("offline")
            return self.presence
        return 220


class PollerTests(unittest.IsolatedAsyncioTestCase):
    async def test_sparse_zones_and_invalidation(self):
        transport = Transport()
        poller = Poller(CommandManager(transport), (1, 6))
        for _ in range(12):
            await poller.step()
        self.assertIn(1539, poller.snapshot())
        self.assertNotIn(515, transport.reads)
        transport.presence = 1
        poller.next_health = 0
        await poller.step()
        self.assertNotIn(1539, poller.snapshot())
        self.assertIn(259, poller.snapshot())

    async def test_failed_probe_invalidates_data(self):
        transport = Transport()
        poller = Poller(CommandManager(transport), (1, 6))
        for _ in range(12):
            await poller.step()
        transport.presence = None
        poller.next_health = 0
        await poller.step()
        self.assertIsNone(poller.snapshot()[9].value)
        self.assertNotIn(259, poller.snapshot())
        self.assertEqual(poller.health.state, "communication_lost")
        # Display retains only previous successes, with original timestamps.
        self.assertEqual(poller.last_good[259].value, 220)
        self.assertEqual(poller.last_good[9].value, 33)
        self.assertLessEqual(poller.next_health - poller.samples[9].timestamp, 2)
        transport.presence = 1
        poller.next_health = 0
        await poller.step()
        self.assertNotIn(1539, poller.last_good)
        self.assertEqual(poller.last_good[9].value, 1)
        manager = poller.manager
        manager.suspend()
        await poller.step()
        self.assertEqual(poller.last_good, {})

    async def test_manual_maintenance_no_reads(self):
        transport = Transport()
        manager = CommandManager(transport)
        poller = Poller(manager, (1,))
        manager.suspend()
        await poller.step()
        self.assertEqual(transport.reads, [])

    async def test_unconfigured_zone_not_healthy(self):
        transport = Transport()
        poller = Poller(CommandManager(transport), (2,))
        await poller.step()
        self.assertEqual(poller.health.state, "zones_lost")

    async def test_individual_presence_history(self):
        transport = Transport()
        poller = Poller(CommandManager(transport), (1, 6))
        await poller.step()
        transport.presence = 1
        poller.next_health = 0
        await poller.step()
        self.assertEqual(poller.presence.missing, (6,))
        transport.presence = None
        poller.next_health = 0
        await poller.step()
        self.assertEqual(poller.presence.missing, ())
        transport.presence = 33
        poller.next_health = 0
        await poller.step()
        self.assertEqual(poller.presence.records[6].loss_count, 1)
        self.assertIsNotNone(poller.presence.records[6].last_return_at)

    async def test_maintenance_between_steps(self):
        transport = Transport()
        manager = CommandManager(transport)
        poller = Poller(manager, (1, 6))
        await poller.step()
        owner = manager.begin_maintenance()
        manager.end_maintenance(owner, resolved=True)
        transport.presence = 1
        await poller.step()
        self.assertEqual(poller.presence.missing, (6,))
        self.assertEqual(poller.presence.records[6].loss_count, 0)
        self.assertEqual(transport.reads, [9, 9])

    async def test_existing_loss_survives_maintenance(self):
        transport = Transport()
        manager = CommandManager(transport)
        poller = Poller(manager, (1, 6))
        await poller.step()
        transport.presence = 1
        poller.next_health = 0
        await poller.step()
        owner = manager.begin_maintenance()
        await poller.step()
        self.assertEqual(poller.presence.records[6].loss_count, 1)
        manager.end_maintenance(owner, resolved=True)
        transport.presence = 33
        await poller.step()
        self.assertEqual(poller.presence.records[6].loss_count, 1)
        self.assertIsNotNone(poller.presence.records[6].last_loss_duration)

    async def test_native_unit_coverage_without_bursts(self):
        transport = Transport()
        poller = Poller(CommandManager(transport), (1, 6), system_bursts=True)
        for _ in range(37):
            await poller.step()
        expected = set(range(25)) | {base + offset for base in (256, 1536)
                                      for offset in (0, 1, 2, 3, 4, 10)}
        self.assertEqual(set(transport.reads), expected)
        self.assertEqual(len(transport.reads), len(expected))
        self.assertEqual(set(poller.samples), expected)
