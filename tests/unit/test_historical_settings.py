import unittest

from custom_components.airzone_flexa.historical_settings import historical_settings
from custom_components.airzone_flexa.recovery_checkpoint import RecoveryCheckpoint, STAGES
from custom_components.airzone_flexa.restoration import ZoneSettings


class HistoricalSettingsTests(unittest.TestCase):
    def setUp(self):
        self.settings = (ZoneSettings(1, 180, 300, 220, 1),)
        self.snapshot = RecoveryCheckpoint("controller", "switch.old", 4, self.settings)

    def decode(self, raw):
        return historical_settings(raw, controller_id="controller", zones=(1,))

    def test_extract_only_settings_at_every_recovery_stage(self):
        current = self.snapshot
        for stage in STAGES:
            if current.stage != stage:
                current = current.advance(stage)
            historical = self.decode(current.export())
            self.assertEqual(historical.settings, self.settings)
            self.assertEqual(historical.switch_id, "switch.old")
            self.assertEqual(historical.mode, 4)
            self.assertFalse(hasattr(historical, "stage"))
            self.assertFalse(hasattr(historical, "recovery_id"))
            with self.assertRaises(ValueError):
                RecoveryCheckpoint.restore(current.export(),
                    controller_id="controller", switch_id="switch.new", zones=(1,))

    def test_no_switch_snapshot(self):
        raw = self.snapshot.export() | {"switch_id": None}
        self.assertIsNone(self.decode(raw).switch_id)

    def test_reject_foreign_identity_invalid_stage_schema_and_zones(self):
        for changes in ({"controller_id": "foreign"}, {"stage": "unknown"},
                        {"switch_id": "light.other"}, {"version": 99},
                        {"mode": 0}, {"unknown": 1},
                        {"settings": []}, {"recovery_id": "invalid"},
                        {"settings": [{"zone": True, "minimum": 180,
                                       "maximum": 300, "target": 220, "state": 1}]},
                        {"settings": [{"zone": 2, "minimum": 180,
                                       "maximum": 300, "target": 220, "state": 1}]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.decode(self.snapshot.export() | changes)
