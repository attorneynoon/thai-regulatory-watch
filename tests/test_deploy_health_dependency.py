"""Review-only regressions for public writes and source-health reporting."""
import os
from pathlib import Path
import subprocess
import unittest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "monitor.yml"


class DeployHealthDependencyTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.jobs = self.workflow["jobs"]
        self.collect = self.jobs["collect"]
        self.steps = self.collect["steps"]
        self.gate = next(s for s in self.steps if s.get("id") == "source_health")
        self.push = next(s for s in self.steps if s.get("name") == "Preserve collected public state and outputs")
        self.upload = next(s for s in self.steps if s.get("name") == "Upload generated site")
        self.diagnostics = next(s for s in self.steps if s.get("name") == "Retain failed candidate diagnostics")
        self.enforce = self.jobs["health"]["steps"][0]

    def test_deploy_requires_collect_and_health(self):
        self.assertEqual(set(self.jobs["deploy"]["needs"]), {"collect", "health"})
        self.assertEqual(self.jobs["health"]["needs"], "collect")
        self.assertEqual(self.jobs["deploy"]["if"], "vars.ENABLE_PAGES == 'true'")
        for job in self.jobs.values():
            self.assertFalse(job.get("continue-on-error", False))

    def test_actual_health_runs_against_candidate_before_public_writes(self):
        self.assertEqual(self.gate["run"], "python -m regwatch health")
        self.assertEqual(self.gate["continue-on-error"], True)
        check = next(s for s in self.steps if s.get("run") == "python -m regwatch check")
        self.assertLess(self.steps.index(check), self.steps.index(self.gate))
        self.assertLess(self.steps.index(self.gate), self.steps.index(self.push))
        self.assertLess(self.steps.index(self.gate), self.steps.index(self.upload))
        self.assertNotIn("if", self.gate)

    def test_both_public_writes_require_exact_success(self):
        self.assertEqual(self.push["if"], "steps.source_health.outcome == 'success'")
        self.assertEqual(self.upload["if"], "vars.ENABLE_PAGES == 'true' && steps.source_health.outcome == 'success'")
        push_steps = [s for s in self.steps if "git push" in s.get("run", "")]
        self.assertEqual(push_steps, [self.push])
        pages_uploads = [s for s in self.steps if s.get("uses", "").startswith("actions/upload-pages-artifact@")]
        self.assertEqual(pages_uploads, [self.upload])
        self.assertFalse(self.push.get("continue-on-error", False))
        self.assertFalse(self.upload.get("continue-on-error", False))

    def test_failure_diagnostics_not_a_pages_artifact(self):
        self.assertEqual(self.diagnostics["if"], "steps.source_health.outcome == 'failure'")
        self.assertTrue(self.diagnostics["uses"].startswith("actions/upload-artifact@"))
        self.assertEqual(set(self.diagnostics["with"]["path"].splitlines()), {"state/monitor.json", "site/api/v1/sources.json"})
        self.assertEqual(self.diagnostics["with"]["retention-days"], 1)
        self.assertEqual(self.diagnostics["with"]["if-no-files-found"], "error")

    def test_health_uses_pre_publication_outcome_not_conclusion(self):
        self.assertEqual(self.collect["outputs"]["source_health"], "${{ steps.source_health.outcome }}")
        self.assertEqual(self.enforce["env"]["SOURCE_HEALTH_OUTCOME"], "${{ needs.collect.outputs.source_health }}")
        self.assertNotIn("continue-on-error", self.enforce)
        self.assertNotIn("if", self.enforce)
        self.assertEqual(len(self.jobs["health"]["steps"]), 1)

    def test_enforcement_success(self):
        result = self._enforce("success")
        self.assertEqual(result.returncode, 0)

    def test_enforcement_fails_closed_on_non_success(self):
        for status in ("failure", "skipped", "cancelled", "", "unknown"):
            with self.subTest(status=status):
                self.assertNotEqual(self._enforce(status).returncode, 0)

    def _enforce(self, status):
        return subprocess.run(["bash", "-c", self.enforce["run"]],
                              env={**os.environ, "SOURCE_HEALTH_OUTCOME": status},
                              capture_output=True, text=True, check=False)

    def test_no_new_dispatch_or_push_trigger(self):
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertEqual(set(triggers), {"schedule", "workflow_dispatch"})
        self.assertEqual(triggers["schedule"], [{"cron": "17 * * * *"}])


if __name__ == "__main__":
    unittest.main()
