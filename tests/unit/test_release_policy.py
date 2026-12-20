"""Release version and branch rules."""
import unittest
from scripts.release_policy import check


class ReleasePolicyTests(unittest.TestCase):
    def test_stable_and_development(self):
        self.assertFalse(check("0.1.7", "main", publishing=True))
        self.assertTrue(check("0.2.0-dev", "dev/modbus-backends", publishing=True))
        self.assertTrue(check("0.2.0-dev.1", "dev/modbus-backends", publishing=True))

    def test_reject_mismatch(self):
        for version, branch in (("0.2.0-dev", "main"), ("0.2.0", "dev/modbus-backends"),
                                ("v0.2.0", "main"), ("0.2.0-dev.0", "dev/test"),
                                ("0.02.0", "main"), ("0.2.0-dev-dev", "dev/test")):
            with self.subTest(version=version, branch=branch), self.assertRaises(ValueError):
                check(version, branch, publishing=True)

    def test_infrastructure_branch_never_publishes(self):
        self.assertFalse(check("0.1.7", "ci/release-management"))
        with self.assertRaises(ValueError):
            check("0.1.7", "ci/release-management", publishing=True)
