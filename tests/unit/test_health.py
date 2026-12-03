import unittest

from custom_components.airzone_flexa.health import HealthGuard
from custom_components.airzone_flexa.command_manager import CommandManager


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.manager = CommandManager(None)
        self.guard = HealthGuard(self.manager)

    def test_partial_presence_is_healthy(self):
        for now in range(0, 181, 15):
            self.guard.observe(now, 32)
        self.assertFalse(self.manager.suspended)

    def test_continuous_loss_and_recovery(self):
        for now in range(0, 120, 15):
            self.guard.observe(now, 0)
        self.assertFalse(self.manager.suspended)
        self.guard.observe(120, None)
        self.assertTrue(self.manager.suspended)
        self.guard.observe(135, 63)
        self.assertTrue(self.manager.suspended)
        self.guard.observe(150, 63)
        self.assertFalse(self.manager.suspended)

    def test_gap_is_not_evidence_of_continuous_loss(self):
        self.guard.observe(0, None)
        self.guard.observe(180, None)
        self.assertFalse(self.manager.suspended)

    def test_manual_suspend_survives_recovery(self):
        self.manager.suspend()
        for now in range(0, 121, 15):
            self.guard.observe(now, None)
        self.guard.observe(135, 63)
        self.guard.observe(150, 63)
        self.assertTrue(self.manager.suspended)
        self.manager.resume()
        self.assertFalse(self.manager.suspended)

    def test_intermittent_failure_resets_timer(self):
        for now in range(0, 120, 15):
            self.guard.observe(now, None)
        self.guard.observe(120, 1)
        self.guard.observe(135, 0)
        self.assertFalse(self.manager.suspended)
