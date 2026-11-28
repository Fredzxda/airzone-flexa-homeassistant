import unittest

from custom_components.airzone_flexa.restoration import ZoneSettings, plan, restoration_writes


class RestorationTests(unittest.TestCase):
    def test_per_zone_limits_and_sparse_addresses(self):
        stages = plan([ZoneSettings(6, 190, 280, 220, 5),
                       ZoneSettings(1, 180, 300, 230, 0)])
        self.assertEqual([w.value for w in stages[1].writes], [180, 190])
        self.assertEqual([w.value for w in stages[2].writes], [300, 280])
        self.assertEqual(stages[2].writes[1].address, 1539)
        self.assertEqual(stages[2].writes[1].presence, 32)
        self.assertEqual([s.settle_seconds for s in stages], [10, 30, 30, 0, 0])

    def test_restore_only_target_and_owned_bits(self):
        writes = restoration_writes([ZoneSettings(2, 180, 300, 220, 0x8007)])
        self.assertEqual(writes[0].value, 220)
        self.assertEqual(writes[1].mask, 5)
        self.assertEqual(writes[1].value & writes[1].mask, 5)

    def test_invalid_snapshot_rejected(self):
        with self.assertRaises(ValueError):
            ZoneSettings(2, 180, 300, 310, 0)

    def test_duplicate_zones_rejected(self):
        zone = ZoneSettings(2, 180, 300, 220, 0)
        with self.assertRaises(ValueError):
            plan([zone, zone])
