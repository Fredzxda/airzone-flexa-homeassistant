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
