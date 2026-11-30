import unittest
from custom_components.airzone_flexa.command_manager import CommandManager
from custom_components.airzone_flexa.poller import Poller


class Bus:
    def __init__(self):
        self.reads = []
        self.writes = []
    async def read(self, address):
        self.reads.append(address)
        return 1 if address == 9 else 220
    async def write(self, address, value):
        self.writes.append((address, value))


class ReadOnlyTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_permission_and_write_block(self):
        bus = Bus()
        manager = CommandManager(bus)
        manager.suspend(reason="intervention")
        self.assertEqual((await manager.execute(9, diagnostic=True)).status, "suspended")
        with self.assertRaises(RuntimeError):
            manager.enable_diagnostic_reads()
        manager.enable_diagnostic_reads(power_confirmed=True)
        self.assertEqual((await manager.execute(9, diagnostic=True)).status, "confirmed")
        self.assertEqual((await manager.execute(259, value=220)).status, "suspended")
        with self.assertRaises(ValueError):
            await manager.execute(259, value=220, diagnostic=True)
        self.assertEqual(bus.writes, [])

    async def test_polling_while_blocked(self):
        bus = Bus()
        manager = CommandManager(bus)
        poller = Poller(manager, (1,))
        manager.suspend(reason="intervention")
        await poller.step()
        self.assertEqual(bus.reads, [])
        manager.enable_diagnostic_reads(power_confirmed=True)
        for _ in range(7):
            await poller.step()
        self.assertEqual(poller.snapshot()[259].value, 220)
        self.assertTrue(manager.suspended)
        self.assertEqual(bus.writes, [])
        manager.suspend(reason="manual")
        before = list(bus.reads)
        await poller.step()
        self.assertEqual(bus.reads, before)
        self.assertEqual(poller.snapshot(), {})

    async def test_active_maintenance_revokes_permission(self):
        manager = CommandManager(Bus())
        manager.suspend(reason="maintenance")
        manager.enable_diagnostic_reads(power_confirmed=True)
        owner = manager.begin_maintenance()
        self.assertFalse(manager.diagnostic_reads_allowed)
        with self.assertRaises(RuntimeError):
            manager.enable_diagnostic_reads(power_confirmed=True)
        manager.end_maintenance(owner, resolved=False)
        self.assertFalse(manager.diagnostic_reads_allowed)

    async def test_startup_not_authorized(self):
        manager = CommandManager(Bus())
        manager.suspend(reason="startup")
        manager.suspend(reason="intervention")
        with self.assertRaises(RuntimeError):
            manager.enable_diagnostic_reads(power_confirmed=True)
