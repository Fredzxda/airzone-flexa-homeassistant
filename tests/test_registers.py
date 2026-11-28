import unittest

from custom_components.airzone_flexa.registers import (
    zone_address, presence_mask, present_zones, decode_temperature,
)


class RegisterTests(unittest.TestCase):
    def test_six_zones(self):
        self.assertEqual(presence_mask(range(1, 7)), 63)
        self.assertEqual(present_zones(63), (1, 2, 3, 4, 5, 6))
        for zone in range(1, 7):
            self.assertEqual(zone_address(zone, 3), 256 * zone + 3)

    def test_sparse_zones(self):
        self.assertEqual(presence_mask([1, 3, 6]), 37)
        self.assertEqual(present_zones(37), (1, 3, 6))
        self.assertEqual(present_zones(0), ())
        self.assertEqual(present_zones(0x8000 | 37), (1, 3, 6))

    def test_invalid_zone(self):
        for zone in (0, 7, 16):
            with self.assertRaises(ValueError):
                zone_address(zone, 3)
            with self.assertRaises(ValueError):
                presence_mask([zone])

    def test_temperature(self):
        self.assertEqual(decode_temperature(225), 22.5)
        self.assertEqual(decode_temperature(65526), -1.0)
