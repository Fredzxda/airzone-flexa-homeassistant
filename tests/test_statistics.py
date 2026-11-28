import unittest

from custom_components.airzone_flexa.command_manager import CommandManager, TransportError


class Transport:
    def __init__(self):
        self.value = 300
        self.fail_once = True

    async def read(self, address):
        if self.fail_once:
            self.fail_once = False
            raise TransportError("temporary")
        return self.value

    async def write(self, address, value):
        self.value = value


class StatisticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovered_command_counts_transport_error(self):
        manager = CommandManager(Transport(), retry_delay=.001)
        result = await manager.execute(1539, value=220, timeout=1)
        self.assertEqual(result.status, "confirmed")
        stats = manager.statistics.snapshot()
        self.assertEqual(stats["commands"]["write.confirmed"], 1)
        self.assertEqual(stats["commands"]["write.recovered"], 1)
        self.assertEqual(stats["operations"]["read.error"], 1)
        self.assertEqual(stats["operations"]["read.success"], 2)
        self.assertEqual(stats["operations"]["write.success"], 1)
        self.assertEqual(stats["errors_by_address"], {1539: 1})
        self.assertEqual(stats["success_rate"], .75)

    async def test_suspended_command_has_no_transport_operation(self):
        manager = CommandManager(Transport())
        manager.suspend()
        await manager.execute(259, value=220)
        stats = manager.statistics.snapshot()
        self.assertEqual(stats["commands"]["write.suspended"], 1)
        self.assertEqual(stats["operations"], {})
        self.assertIsNone(stats["success_rate"])
