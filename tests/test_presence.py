import unittest
from custom_components.airzone_flexa.presence import PresenceTracker


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.tracker = PresenceTracker((1, 6), clock=lambda: self.now)

    def test_partial_loss_and_return(self):
        self.tracker.observe(33)
        self.now = 115
        self.tracker.observe(1)
        self.assertEqual(self.tracker.missing, (6,))
        self.tracker.observe(1)
        self.assertEqual(self.tracker.records[6].loss_count, 1)
        self.now = 130
        self.tracker.observe(33)
        self.assertEqual(self.tracker.records[6].last_loss_duration, 15)
        self.assertEqual(self.tracker.records[1].loss_count, 0)

    def test_unknown_not_absent(self):
        self.tracker.observe(33)
        self.tracker.observe(None)
        self.assertEqual(self.tracker.missing, ())
        self.assertEqual(self.tracker.records[6].state, "unknown")
        self.assertTrue(self.tracker.records[6].last_confirmed)
        self.assertEqual(self.tracker.records[6].loss_count, 0)
        self.tracker.observe(1)
        self.assertEqual(self.tracker.records[6].loss_count, 1)

    def test_initial_absence_not_transition(self):
        self.tracker.observe(1)
        self.assertEqual(self.tracker.missing, (6,))
        self.assertEqual(self.tracker.records[6].loss_count, 0)

    def test_maintenance_not_counted(self):
        self.tracker.observe(33)
        self.tracker.observe(None, maintenance=True)
        self.assertEqual(self.tracker.records[6].state, "maintenance")
        self.tracker.observe(None)
        self.tracker.observe(1)
        self.assertEqual(self.tracker.records[6].loss_count, 0)
        self.assertEqual(self.tracker.missing, (6,))

    def test_unconfigured_bits_ignored(self):
        self.tracker.observe(63)
        self.assertEqual(self.tracker.present, (1, 6))
