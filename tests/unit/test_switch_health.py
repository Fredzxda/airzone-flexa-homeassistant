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

    def qualify(self):
        g = self.guard
        g.observe_switch(0, "on")
        g.observe_probe(15, confirmed=True)
        g.observe_probe(30, confirmed=True)
        self.assertTrue(g.electrically_qualified())
        self.assertTrue(g.can_restart(30))
        return g

    def test_isolated_modbus_failure_preserves_electrical_qualification(self):
        g = self.qualify()
        g.observe_probe(45, confirmed=False)
        g.tick(45, obligations_clear=False)
        self.assertTrue(g.electrically_qualified())
        self.assertFalse(g.can_restart(45))
        g.observe_probe(60, confirmed=True)
        g.tick(60, obligations_clear=True)
        self.assertTrue(g.electrically_qualified())
        self.assertFalse(g.can_restart(60))
        g.observe_probe(75, confirmed=True)
        self.assertTrue(g.can_restart(75))
        self.assertEqual(g.drain_events(), ())

    def test_stale_modbus_evidence_blocks_cut_not_qualification(self):
        g = self.qualify()
        self.assertTrue(g.electrically_qualified())
        self.assertFalse(g.can_restart(61))

    def test_switch_loss_revokes_qualification_immediately(self):
        for state in ("off", "unknown"):
            with self.subTest(state=state):
                self.setUp()
                g = self.qualify()
                g.observe_switch(31, state)
                self.assertFalse(g.electrically_qualified())
                self.assertFalse(g.can_restart(31))
                g.observe_switch(32, "on")
                g.observe_probe(47, confirmed=True)
                self.assertFalse(g.electrically_qualified())
                g.observe_probe(62, confirmed=True)
                self.assertTrue(g.electrically_qualified())

    def test_durable_incoherence_revokes_latched_qualification(self):
        g = self.qualify()
        g.hold_incoherence(31)
        self.assertFalse(g.electrically_qualified())
        self.assertFalse(g.can_restart(31))
        g.observe_probe(45, confirmed=True)
        g.observe_probe(60, confirmed=True)
        g.release_incoherence(60)
        g.tick(60, obligations_clear=True)
        self.assertTrue(g.electrically_qualified())
        self.assertTrue(g.can_restart(60))

    def test_initial_and_explicit_invalidation_require_new_evidence(self):
        self.assertFalse(self.guard.electrically_qualified())
        g = self.qualify()
        g.invalidate(31)
        self.assertFalse(g.electrically_qualified())
        self.assertFalse(g.can_restart(31))
        g.tick(32, obligations_clear=True)
        g.observe_probe(45, confirmed=True)
        self.assertFalse(g.electrically_qualified())
        g.observe_probe(60, confirmed=True)
        self.assertTrue(g.electrically_qualified())

    def test_power_operation_revokes_qualification_until_requalified(self):
        g = self.qualify()
        g.begin_power_operation(31)
        self.assertFalse(g.electrically_qualified())
        self.assertFalse(g.can_restart(31))
        g.end_power_operation(36, "on")
        g.tick(37, obligations_clear=True)
        g.observe_probe(51, confirmed=True)
        self.assertFalse(g.electrically_qualified())
        g.observe_probe(66, confirmed=True)
        self.assertTrue(g.electrically_qualified())
