import unittest
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint, STAGES
from custom_components.airzone_flexa.restoration import ZoneSettings


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.initial = RecoveryCheckpoint("controller", "switch", 3,
                                          (ZoneSettings(1, 180, 300, 220, 4),))
        self.identity = dict(controller_id="controller", switch_id="switch", zones=[1])

    def test_roundtrip_every_stage(self):
        current = self.initial
        for stage in STAGES:
            if current.stage != stage:
                current = current.advance(stage)
            self.assertEqual(RecoveryCheckpoint.restore(current.export(), **self.identity), current)
            self.assertEqual(current.settings, self.initial.settings)

    def test_identity_mismatch(self):
        for key, value in (("controller_id", "other"), ("switch_id", "other"), ("zones", [2])):
            with self.subTest(key=key), self.assertRaises(ValueError):
                RecoveryCheckpoint.restore(self.initial.export(), **(self.identity | {key: value}))

    def test_invalid_transition(self):
        with self.assertRaises(ValueError):
            self.initial.advance("minimum")
        with self.assertRaises(ValueError):
            self.initial.advance("prepared")

    def test_invalid_payload(self):
        for key, value in (("version", 2), ("mode", 0), ("stage", "unknown")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                RecoveryCheckpoint.restore(self.initial.export() | {key: value}, **self.identity)
