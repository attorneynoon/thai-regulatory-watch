"""Review-only regression: failed health must block Pages deploy."""
from pathlib import Path
import unittest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "monitor.yml"


class DeployHealthDependencyTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.jobs = self.workflow["jobs"]

    def test_deploy_requires_collect_and_health(self):
        self.assertEqual(set(self.jobs["deploy"]["needs"]), {"collect", "health"})
        self.assertEqual(self.jobs["health"]["needs"], "collect")

    def test_no_status_override_and_pages_toggle_preserved(self):
        # GitHub implicitly applies success() when a job condition has no
        # status-check function. A failed/skipped/cancelled dependency blocks it.
        self.assertEqual(self.jobs["deploy"]["if"], "vars.ENABLE_PAGES == 'true'")
        self.assertFalse(self.jobs["health"].get("continue-on-error", False))
        self.assertFalse(self.jobs["deploy"].get("continue-on-error", False))
        self.assertIn({"run": "python -m regwatch health"}, self.jobs["health"]["steps"])

    def test_no_new_dispatch_or_push_trigger(self):
        # YAML 1.1 parses the bare key 'on' as True.
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertEqual(set(triggers), {"schedule", "workflow_dispatch"})
        self.assertEqual(triggers["schedule"], [{"cron": "17 * * * *"}])


if __name__ == "__main__":
    unittest.main()
