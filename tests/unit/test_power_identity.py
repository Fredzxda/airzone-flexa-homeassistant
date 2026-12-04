import unittest

from custom_components.airzone_flexa.power_identity import mismatched_marker


class PowerIdentityTests(unittest.TestCase):
    def test_clean_pending_and_incoherent_identities(self):
        for marker in ({"pending": False, "switch_id": None},
                       {"pending": False, "switch_id": "switch.old"},
                       {"pending": True, "switch_id": "switch.old"},
                       {"pending": False, "incoherent": True, "switch_id": "switch.old"}):
            with self.subTest(marker=marker):
                self.assertTrue(mismatched_marker(marker, "switch.new"))
                self.assertFalse(mismatched_marker(marker, marker["switch_id"]))

    def test_unknown_or_inconsistent_evidence_is_not_a_clean_marker(self):
        for marker in (None, {}, {"pending": 0, "switch_id": None},
                       {"pending": True, "switch_id": None},
                       {"pending": True, "incoherent": True, "switch_id": "switch.old"},
                       {"pending": False, "switch_id": "light.other"},
                       {"pending": False, "switch_id": "switch."},
                       {"pending": False, "switch_id": None, "unknown": True}):
            with self.subTest(marker=marker):
                self.assertFalse(mismatched_marker(marker, "switch.new"))
