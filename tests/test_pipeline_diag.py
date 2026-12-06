import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pipeline_diag import (
    YAML_PROCESS_TYPE,
    branch_matches,
    diagnose_no_trigger,
    diagnose_no_workflow_run,
)


class PipelineDiagnosticsTests(unittest.TestCase):
    def test_branch_filters_support_refs_globs_and_exclusions(self) -> None:
        self.assertTrue(branch_matches("refs/heads/feature/demo", ["feature/*"], []))
        self.assertFalse(branch_matches("main", ["release/*"], []))
        self.assertFalse(branch_matches("release/blocked", ["release/*"], ["release/blocked"]))
        self.assertTrue(branch_matches("main", [], []))

    def test_ado_yaml_trigger_none_reports_disabled_ci(self) -> None:
        definition = {
            "queueStatus": "enabled",
            "repository": {"name": "workflow-agent-demo"},
            "process": {"type": YAML_PROCESS_TYPE},
            "triggers": [],
        }

        findings = diagnose_no_trigger(definition, "trigger: none", "main", "merge", "workflow-agent-demo")

        self.assertTrue(any("trigger: none" in finding for finding in findings))

    def test_ado_diagnosis_combines_queue_repo_and_skip_ci_findings(self) -> None:
        definition = {
            "queueStatus": "paused",
            "repository": {"name": "other-repo"},
            "process": {"type": YAML_PROCESS_TYPE},
            "triggers": [],
        }

        findings = diagnose_no_trigger(
            definition, "trigger: none", "main", "Merge [skip ci]", "workflow-agent-demo"
        )

        self.assertEqual(len(findings), 4)
        self.assertTrue(any("paused" in finding for finding in findings))
        self.assertTrue(any("other-repo" in finding for finding in findings))
        self.assertTrue(any("skip-CI" in finding for finding in findings))
        self.assertTrue(any("trigger: none" in finding for finding in findings))

    def test_github_diagnosis_reports_disabled_workflow_and_branch_mismatch(self) -> None:
        workflow = {"state": "disabled_manually"}
        yaml_text = "on:\n  push:\n    branches: [main]\n"

        findings = diagnose_no_workflow_run(workflow, yaml_text, "develop", "Merge [skip ci]")

        self.assertTrue(any("disabled manually" in finding for finding in findings))
        self.assertTrue(any("skip-CI" in finding for finding in findings))
        self.assertTrue(any("does not cover branch 'develop'" in finding for finding in findings))


if __name__ == "__main__":
    unittest.main()