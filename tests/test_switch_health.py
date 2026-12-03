import unittest
from custom_components.airzone_flexa.switch_health import SwitchHealth


class SwitchHealthTests(unittest.TestCase):
    def setUp(self):
        self.guard = SwitchHealth(configured=True)
        self.guard.tick(0, obligations_clear=True)

    def test_recovery(self):
        g = self.guard
        g.observe_switch(0, "off")
        g.observe_switch(1, "on")
        g.observe_probe(16, confirmed=True)
        self.assertTrue(g.degraded)
        g.observe_probe(31, confirmed=True)
        self.assertFalse(g.degraded)
        self.assertTrue(g.can_restart(31))
        self.assertEqual(g.drain_events(), ())

    def test_notifications(self):
        g = self.guard
        g.observe_switch(0, "unknown")
        g.tick(119, obligations_clear=True)
        self.assertEqual(g.drain_events(), ())
        g.tick(120, obligations_clear=True)
        g.tick(130, obligations_clear=True)
        self.assertEqual(g.drain_events(), ("switch_degraded",))
        g.observe_switch(131, "on")
        g.observe_probe(146, confirmed=True)
        g.observe_probe(161, confirmed=True)
        self.assertEqual(g.drain_events(), ("switch_recovered",))

    def test_obligations_block(self):
        g = self.guard
        g.observe_switch(0, "off")
        g.tick(1, obligations_clear=False)
        g.observe_switch(2, "on")
        g.observe_probe(17, confirmed=True)
        g.observe_probe(32, confirmed=True)
        self.assertTrue(g.degraded)
        g.tick(33, obligations_clear=True)
        self.assertFalse(g.degraded)

    def test_no_switch(self):
        g = SwitchHealth(configured=False)
        g.observe_switch(0, "unknown")
        g.tick(200, obligations_clear=True)
        self.assertFalse(g.degraded)
        self.assertFalse(g.can_restart(200))
        self.assertEqual(g.drain_events(), ())

    def test_failed_probe_resets(self):
        g = self.guard
        g.observe_switch(0, "off")
        g.observe_switch(1, "on")
        g.observe_probe(16, confirmed=True)
        g.observe_probe(31, confirmed=False)
        g.observe_probe(46, confirmed=True)
        self.assertTrue(g.degraded)
        g.observe_probe(61, confirmed=True)
        self.assertFalse(g.degraded)

    def test_stale_probe(self):
        g = self.guard
        g.observe_switch(0, "on")
        g.observe_probe(15, confirmed=True)
        g.observe_probe(30, confirmed=True)
        self.assertTrue(g.can_restart(30))
        self.assertFalse(g.can_restart(61))

    def test_maintenance_invalidates(self):
        g = self.guard
        g.observe_switch(0, "on")
        g.observe_probe(15, confirmed=True)
        g.observe_probe(30, confirmed=True)
        g.invalidate(31)
        self.assertFalse(g.can_restart(31))

    def test_gap_resets(self):
        g = self.guard
        g.observe_switch(0, "off")
        g.observe_switch(1, "on")
        g.observe_probe(16, confirmed=True)
        g.observe_probe(50, confirmed=True)
        self.assertTrue(g.degraded)
        g.observe_probe(65, confirmed=True)
        self.assertFalse(g.degraded)

    def test_planned_off_does_not_notify(self):
        g = self.guard
        g.observe_switch(0, "on")
        g.begin_power_operation(1)
        g.observe_switch(2, "off")
        g.tick(130, obligations_clear=False)
        self.assertEqual(g.drain_events(), ())
        self.assertFalse(g.can_restart(130))
        g.end_power_operation(131, "unknown")
        self.assertTrue(g.degraded)
        g.tick(251, obligations_clear=False)
        self.assertEqual(g.drain_events(), ("switch_degraded",))
