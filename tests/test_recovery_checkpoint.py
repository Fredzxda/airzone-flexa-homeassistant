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

    def test_unique_identity_for_identical_settings(self):
        other = RecoveryCheckpoint("controller", "switch", 3, self.initial.settings)
        self.assertNotEqual(other.recovery_id, self.initial.recovery_id)
        self.assertNotEqual(other, self.initial)

    def test_identity_survives_all_stages(self):
        current = self.initial
        for stage in STAGES[1:]:
            current = current.advance(stage)
            self.assertEqual(current.recovery_id, self.initial.recovery_id)

    def test_missing_or_invalid_recovery_identity_fails_closed(self):
        data = self.initial.export()
        data.pop("recovery_id")
        with self.assertRaises((KeyError, ValueError)):
            RecoveryCheckpoint.restore(data, **self.identity)
        for value in (None, "", "invalid"):
            with self.assertRaises(ValueError):
                RecoveryCheckpoint.restore(data | {"recovery_id": value}, **self.identity)
