"""Tests for fail-safe PR qualification reuse and CI consistency."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_reuse

SHA = "a" * 40
WORKFLOW = ".github/workflows/integration-tests.yml"
REPO = "owner/test"
BRANCH = "dev/ci"
EVENT = {"pull_request": {"head": {
    "repo": {"full_name": REPO}, "sha": SHA, "ref": BRANCH,
}}}


def run(**overrides):
    return {
        "head_sha": SHA, "head_branch": BRANCH, "path": WORKFLOW,
        "event": "push", "id": 9, "run_attempt": 1,
        "status": "completed", "conclusion": "success",
    } | overrides


class QualificationReuseTests(unittest.TestCase):
    def reusable(self, runs):
        return ci_reuse.qualified_push(runs, head_sha=SHA, branch=BRANCH,
                                      workflow=WORKFLOW)

    def test_exact_green_push(self):
        self.assertTrue(self.reusable([run()]))

    def test_unqualified_runs(self):
        for changed in (
            {"head_sha": "b" * 40}, {"head_branch": "main"}, {"path": "other"},
            {"event": "pull_request"}, {"status": "in_progress"},
            {"conclusion": "failure"}, {"conclusion": "cancelled"},
            {"conclusion": "skipped"},
        ):
            with self.subTest(changed=changed):
                self.assertFalse(self.reusable([run(**changed)]))
        self.assertFalse(self.reusable([]))

    def test_latest_attempt_must_pass(self):
        self.assertFalse(self.reusable([run(), run(run_attempt=2, conclusion="failure")]))
        self.assertFalse(self.reusable([run(), run(id=10, status="queued")]))
        self.assertTrue(self.reusable([run(), run(id=10)]))

    @patch("scripts.ci_reuse.command")
    def test_identical_pr_tree(self, command):
        command.side_effect = ["tree", "tree", json.dumps({"workflow_runs": [run()]})]
        self.assertTrue(ci_reuse.can_reuse(EVENT, REPO, WORKFLOW))
        self.assertEqual(command.call_count, 3)

    @patch("scripts.ci_reuse.command")
    def test_different_merge_tree(self, command):
        command.side_effect = ["merge-tree", "push-tree"]
        self.assertFalse(ci_reuse.can_reuse(EVENT, REPO, WORKFLOW))
        self.assertEqual(command.call_count, 2)

    @patch("scripts.ci_reuse.command")
    def test_unavailable_evidence_falls_back_to_full_run(self, command):
        command.side_effect = subprocess.CalledProcessError(1, ["git"])
        with tempfile.TemporaryDirectory() as work:
            event_path = Path(work) / "event.json"
            output = Path(work) / "output"
            event_path.write_text(json.dumps(EVENT))
            with patch.dict(os.environ, {
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": str(event_path),
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_OUTPUT": str(output),
            }), patch("sys.argv", ["ci_reuse", "--workflow", WORKFLOW]):
                ci_reuse.main()
            self.assertEqual(output.read_text(), "reuse=false\n")

    @patch("scripts.ci_reuse.command")
    def test_fork_never_reuses(self, command):
        self.assertFalse(ci_reuse.can_reuse(EVENT, "other/repo", WORKFLOW))
        command.assert_not_called()


class CiConfigurationTests(unittest.TestCase):
    def test_single_python_and_dependency_cache(self):
        root = Path(__file__).resolve().parents[2]
        self.assertRegex((root / ".python-version").read_text().strip(), r"^3\.\d+$")
        for file in ("unit-tests.yml", "integration-tests.yml"):
            content = (root / ".github" / "workflows" / file).read_text()
            with self.subTest(workflow=file):
                self.assertIn("  push:\n", content)
                self.assertIn("  pull_request:\n", content)
                self.assertNotIn("paths-ignore:", content)
                self.assertNotIn("python-version:", content)
                setups = content.count("uses: actions/setup-python@")
                self.assertGreater(setups, 0)
                self.assertEqual(setups, content.count("python-version-file: .python-version"))
                self.assertEqual(setups, content.count("cache: pip"))
                self.assertEqual(setups, content.count("cache-dependency-path:"))
                self.assertIn(".github/requirements/modbus.txt", content)
                self.assertIn("pip install -r", content)
        self.assertIn("-r modbus.txt", (root / ".github/requirements/homeassistant.txt").read_text())
