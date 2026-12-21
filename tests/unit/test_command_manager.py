"""Tests using a simulated register transport."""
import asyncio
import unittest

from custom_components.airzone_flexa.command_manager import CommandManager, TransportError


class FakeTransport:
    def __init__(self):
        self.words = {9: 15, 256: 0, 259: 300, 515: 300}
        self.fail = set()
        self.lost_ack = False
        self.writes = []

    async def read(self, address):
        await asyncio.sleep(0)
        if address in self.fail:
            raise TransportError("Unavailable")
        return self.words[address]

    async def write(self, address, value):
        await asyncio.sleep(0)
        self.words[address] = value
        self.writes.append((address, value))
        if self.lost_ack:
            self.lost_ack = False
            raise TransportError("Lost acknowledgement")


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_zone_recovers_without_blocking_others(self):
        transport = FakeTransport()
        transport.fail.add(515)
        manager = CommandManager(transport, retry_delay=.01)
        pending = asyncio.create_task(manager.execute(515, value=220, timeout=1))
        healthy = await manager.execute(259, value=220, timeout=1)
        self.assertEqual(healthy.status, "confirmed")
        self.assertFalse(pending.done())
        transport.fail.clear()
        self.assertEqual((await pending).status, "confirmed")
        self.assertEqual(transport.words[515], 220)

    async def test_lost_ack_does_not_repeat_write(self):
        transport = FakeTransport()
        transport.lost_ack = True
        manager = CommandManager(transport, retry_delay=.001)
        result = await manager.execute(515, value=220, timeout=1)
        self.assertEqual(result.status, "confirmed")
        self.assertEqual(transport.writes, [(515, 220)])

    async def test_masked_updates_preserve_other_bits(self):
        transport = FakeTransport()
        manager = CommandManager(transport)
        await asyncio.gather(manager.execute(256, value=4, mask=4),
                             manager.execute(256, value=1, mask=1))
        self.assertEqual(transport.words[256], 5)

    async def test_expired_request_never_writes_later(self):
        transport = FakeTransport()
        transport.fail.add(515)
        manager = CommandManager(transport, retry_delay=.005)
        result = await manager.execute(515, value=220, timeout=.03)
        self.assertEqual(result.status, "expired")
        transport.fail.clear()
        await asyncio.sleep(.02)
        self.assertEqual(transport.writes, [])

    async def test_suspend_invalidates_pending_request(self):
        transport = FakeTransport()
        transport.fail.add(515)
        manager = CommandManager(transport, retry_delay=.01)
        pending = asyncio.create_task(manager.execute(515, value=220, timeout=1))
        await asyncio.sleep(.005)
        manager.suspend()
        await manager.drain()
        manager.resume()
        transport.fail.clear()
        self.assertEqual((await pending).status, "suspended")
        self.assertEqual(transport.writes, [])

    async def test_latest_setpoint_wins(self):
        transport = FakeTransport()
        transport.fail.add(515)
        manager = CommandManager(transport, retry_delay=.01)
        old = asyncio.create_task(manager.execute(515, value=220, timeout=1))
        await asyncio.sleep(.005)
        new = asyncio.create_task(manager.execute(515, value=240, timeout=1))
        self.assertEqual((await old).status, "superseded")
        transport.fail.clear()
        self.assertEqual((await new).status, "confirmed")
        self.assertEqual(transport.writes, [(515, 240)])

    async def test_six_zone_restoration(self):
        transport = FakeTransport()
        transport.words[9] = 63
        addresses = [256 * zone + 3 for zone in range(1, 7)]
        transport.words.update({address: 300 for address in addresses})
        transport.fail.add(addresses[5])
        manager = CommandManager(transport, retry_delay=.01)
        tasks = [asyncio.create_task(manager.execute(address, value=220,
                 presence_mask=1 << index, timeout=1))
                 for index, address in enumerate(addresses)]
        results = await asyncio.gather(*tasks[:5])
        self.assertTrue(all(result.status == "confirmed" for result in results))
        self.assertFalse(tasks[5].done())
        transport.fail.clear()
        self.assertEqual((await tasks[5]).status, "confirmed")
        self.assertTrue(all(transport.words[address] == 220 for address in addresses))

    async def test_blocked_supervision_preserves_epoch_and_protection(self):
        transport = FakeTransport()
        transport.words[0] = 4
        manager = CommandManager(transport)
        manager.suspend(reason="startup")
        epoch = manager.maintenance_epoch
        for address, expected in ((0, 4), (9, 15)):
            result = await manager.execute(address, blocked_probe=True, max_attempts=1)
            self.assertEqual((result.status, result.value), ("confirmed", expected))
        self.assertEqual(manager.maintenance_epoch, epoch)
        self.assertEqual(manager.suspension_reasons, {"startup"})
        self.assertEqual(manager.statistics.snapshot()["operations"]["read.success"], 2)
        self.assertEqual((await manager.execute(256, value=4)).status, "suspended")
        self.assertEqual(transport.writes, [])

    async def test_blocked_supervision_rejects_writes_and_other_registers(self):
        manager = CommandManager(FakeTransport())
        manager.suspend(reason="startup")
        for kwargs in ({"address": 0, "value": 4}, {"address": 258},
                       {"address": 0, "count": 2}, {"address": 9, "presence_mask": 1},
                       {"address": 9, "health_probe": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                await manager.execute(blocked_probe=True, max_attempts=1, **kwargs)
        self.assertEqual(manager.statistics.snapshot()["operations"], {})

    async def test_blocked_supervision_refuses_active_owner_and_other_suspensions(self):
        manager = CommandManager(FakeTransport())
        self.assertEqual((await manager.execute(9, blocked_probe=True,
                         max_attempts=1)).status, "suspended")
        manager.suspend(reason="startup")
        owner = manager.begin_maintenance()
        self.assertEqual((await manager.execute(9, blocked_probe=True,
                         max_attempts=1)).status, "suspended")
        manager.end_maintenance(owner, resolved=True)
        manager.suspend(reason="manual")
        self.assertEqual((await manager.execute(9, blocked_probe=True,
                         max_attempts=1)).status, "suspended")
        self.assertEqual(manager.statistics.snapshot()["operations"], {})
