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


    def test_entity_duration_persistence_and_legacy_restore(self):
        from custom_components.airzone_flexa.statistics import Statistics, PersistentStatistics
        stats = PersistentStatistics()
        stats.command("entity_write", "confirmed", 2, 6.0)
        stats.command("entity_write", "expired", 4, 120.0)
        stats.command("read", "confirmed", 1)
        for snapshot in (stats.snapshot(), stats.cumulative_snapshot()):
            self.assertEqual(snapshot["entity_command_duration_count"], 2)
            self.assertEqual(snapshot["entity_command_mean_seconds"], 63.0)
            self.assertEqual(snapshot["entity_command_max_seconds"], 120.0)
            self.assertEqual(snapshot["commands"]["entity_write.recovered"], 1)
        data = stats.cumulative.export()
        self.assertEqual(Statistics.restore(data).snapshot()["entity_command_mean_seconds"], 63.0)
        for key in ("entity_duration_sum", "entity_duration_max", "entity_duration_count"):
            data.pop(key)
        self.assertIsNone(Statistics.restore(data).snapshot()["entity_command_mean_seconds"])
