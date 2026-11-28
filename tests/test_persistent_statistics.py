import json
import unittest

from custom_components.airzone_flexa.statistics import PersistentStatistics, Statistics


class PersistenceTests(unittest.TestCase):
    def test_roundtrip_and_new_session(self):
        first = PersistentStatistics()
        first.operation("read", 515, "error", .3)
        first.operation("read", 515, "success", .2)
        first.command("write", "confirmed", 2)
        second = PersistentStatistics()
        second.cumulative = Statistics.restore(json.loads(json.dumps(first.cumulative.export())))
        self.assertEqual(second.snapshot()["operations"], {})
        self.assertEqual(second.cumulative_snapshot(), first.cumulative_snapshot())
        second.operation("read", 515, "success", .4)
        self.assertEqual(second.cumulative_snapshot()["operations"]["read.success"], 2)
        self.assertAlmostEqual(second.cumulative_snapshot()["mean_success_seconds"], .3)
        self.assertEqual(second.cumulative_snapshot()["max_success_seconds"], .4)

    def test_reset_both_scopes(self):
        stats = PersistentStatistics()
        stats.operation("read", 9, "error", .2)
        revision = stats.revision
        stats.reset()
        self.assertGreater(stats.revision, revision)
        self.assertEqual(stats.snapshot()["operations"], {})
        self.assertEqual(stats.cumulative_snapshot()["operations"], {})
        self.assertIsNone(stats.cumulative_snapshot()["success_rate"])
