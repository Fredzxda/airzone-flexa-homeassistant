"""Pure policy coverage, production 120-second threshold without wall-clock delay."""
import unittest
from custom_components.airzone_flexa.absence_recovery import AbsenceRecovery


class AbsenceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.policy = AbsenceRecovery()
        self.epoch = 0
        self.snapshot = lambda: (4, ("saved",))

    def observe(self, now, word):
        self.policy.observe(now, word, mask=63, epoch=self.epoch,
                            max_gap=30, snapshot=self.snapshot)

    def eligible(self, now):
        return self.policy.eligible(now, epoch=self.epoch, delay=120, max_gap=30)

    def loss(self, start=15):
        for now in range(start, start + 121, 15):
            self.observe(now, 0)

    def test_continuous_loss_freezes_snapshot_and_consumes_once(self):
        self.observe(0, 63)
        self.observe(15, 0)
        self.snapshot = lambda: (4, ("different",))
        for now in range(30, 136, 15):
            self.observe(now, 0)
        self.assertIsNone(self.eligible(134))
        candidate = self.eligible(135)
        self.assertEqual(candidate.settings, ("saved",))
        self.policy.consume(candidate)
        self.observe(150, 0)
        self.assertIsNone(self.eligible(150))

    def test_unknown_and_initial_absence_never_authorize(self):
        self.loss(0)
        self.assertIsNone(self.eligible(120))
        self.observe(135, 63)
        self.observe(150, 0)
        self.observe(165, None)
        self.loss(180)
        self.assertIsNone(self.eligible(300))

    def test_partial_loss_and_stale_settings_do_not_authorize(self):
        self.observe(0, 63)
        for now in range(15, 136, 15):
            self.observe(now, 31)
        self.assertIsNone(self.eligible(135))
        def stale():
            raise ValueError("Stale settings")
        self.snapshot = stale
        self.loss(150)
        self.assertIsNone(self.eligible(270))

    def test_gap_and_maintenance_epoch_invalidate_candidate(self):
        self.observe(0, 63)
        self.observe(15, 0)
        self.loss(60)
        self.assertIsNone(self.eligible(180))
        self.observe(195, 63)
        self.observe(210, 0)
        self.epoch += 1
        self.loss(225)
        self.assertIsNone(self.eligible(345))

    def test_return_requires_new_full_observation(self):
        self.observe(0, 63)
        self.loss()
        self.policy.consume(self.eligible(135))
        self.observe(150, 1)
        self.loss(165)
        self.assertIsNone(self.eligible(285))
        self.observe(300, 63)
        self.loss(315)
        self.assertIsNotNone(self.eligible(435))
