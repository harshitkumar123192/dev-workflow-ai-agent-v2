import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_core import AgentDecision, WorkItem
from engine import Workflow, _Stop, _Warn
from tools import DevWorkflowTools, ToolResult


VALID = {
    "page": "demo",
    "test_case": "checks sample",
    "expected": "updated",
    "actual": "updated",
    "passed": True,
}


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "demo.py").write_text("updated", encoding="utf-8")
        self.tools = DevWorkflowTools.__new__(DevWorkflowTools)
        self.tools._clone_dir = temp.name
        self.tools._current_item = WorkItem("DEMO-1", "Demo", "Example")
        self.tools._changed_files = ["demo.py"]
        self.tools._llm = Mock(available=True)
        self.tools._jira_base_url = ""
        self.tools._test_summary_md = None
        self.tools.timeline = []
        self.report_path = self.root / "test-report-DEMO-1.html"

    def assess(self, response):
        self.tools._llm.complete.return_value = response
        with patch("tools.tempfile.gettempdir", return_value=str(self.root)):
            result = self.tools.run_tests()
        return result, self.report_path.read_text(encoding="utf-8"), self.tools._test_summary_md

    def assert_unavailable(self, result, html, markdown):
        self.assertFalse(result.ok)
        self.assertTrue(result.warning)
        for output in (result.message, html, markdown, self.tools.timeline[-1]):
            self.assertIn("Assessment unavailable", output)
            self.assertNotIn("tests passed", output)
        self.assertNotIn("class='pass'", html)

    def test_empty_malformed_and_wrong_structures_never_pass(self):
        for response in ("", " ", "[]", "not-json", "null", "true", "{}", "[{}]",
                         json.dumps([dict(VALID, passed="false")]),
                         json.dumps([dict(VALID, passed=1)]),
                         json.dumps([dict(VALID, actual=None)]),
                         json.dumps([VALID, {}])):
            with self.subTest(response=response):
                self.assert_unavailable(*self.assess(response))

    def test_missing_model_or_sdk_failure_is_unavailable(self):
        self.tools._llm.available = False
        self.assert_unavailable(*self.assess(json.dumps([VALID])))
        self.tools._llm.available = True
        self.tools._llm.complete.side_effect = RuntimeError("SDK failed")
        self.assert_unavailable(*self.assess(json.dumps([VALID])))

    def test_missing_changed_file_cannot_produce_partial_pass(self):
        self.tools._changed_files.append("missing.py")
        self.assert_unavailable(*self.assess(json.dumps([VALID])))
        self.tools._llm.complete.assert_not_called()

    def test_invalid_utf8_cannot_silently_drop_bytes(self):
        (self.root / "demo.py").write_bytes(b"invalid \xff")
        self.assert_unavailable(*self.assess(json.dumps([VALID])))
        self.tools._llm.complete.assert_not_called()

    def test_zero_files_cannot_count_as_success(self):
        self.tools._changed_files = []
        self.assert_unavailable(*self.assess(json.dumps([VALID])))

    def test_valid_json_and_fenced_json_still_pass(self):
        for text in (json.dumps([VALID]), "  ```json\n" + json.dumps([VALID]) + "\n```  "):
            result, html, markdown = self.assess(text)
            self.assertTrue(result.ok, result.message)
            self.assertFalse(result.warning)
            self.assertIn("1/1 tests passed", result.message)
            self.assertIn("All 1 tests passed", html)
            self.assertIn("All 1 tests passed", markdown)

    def test_explicit_failure_is_not_unavailable(self):
        result, html, markdown = self.assess(json.dumps([VALID, dict(VALID, passed=False)]))
        self.assertFalse(result.ok)
        self.assertFalse(result.warning)
        self.assertIn("1/2 tests passed", result.message)
        self.assertIn("1/2 tests FAILED", html)
        self.assertIn("1/2 tests FAILED", markdown)

    def test_unavailable_overwrites_previous_success_report(self):
        self.assess(json.dumps([VALID]))
        self.assert_unavailable(*self.assess("[]"))


class AssessmentWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.workflow = Workflow({}, "DEMO-1", self.events.append)
        self.item = WorkItem("DEMO-1", "Demo", "Example")
        self.tools = Mock()
        self.tools.run_tests.return_value = ToolResult(False, "Assessment unavailable.", warning=True)

    def test_initial_unavailable_emits_warning_and_stops_before_push(self):
        with patch("engine.decide_next_action", return_value=AgentDecision("run_tests", "test")):
            with self.assertRaisesRegex(_Warn, "Assessment unavailable"):
                self.workflow._loop(Mock(), self.tools, self.item)
        self.assertEqual("warning", self.events[-1]["status"])
        self.tools.commit_and_push.assert_not_called()

    def test_run_finished_warning_reaches_terminal_and_web_events(self):
        self.tools.get_work_item.return_value = self.item
        self.tools.timeline = ["Assessment unavailable."]
        with (
            patch("engine.LLMClient"),
            patch("engine.DevWorkflowTools", return_value=self.tools),
            patch("engine.decide_next_action", return_value=AgentDecision("run_tests", "test")),
        ):
            self.assertEqual("warning", self.workflow.run())
        self.assertEqual("step_finished", self.events[-2]["type"])
        self.assertEqual("warning", self.events[-2]["status"])
        self.assertEqual("run_finished", self.events[-1]["type"])
        self.assertEqual("warning", self.events[-1]["status"])
        self.assertIn("Assessment unavailable", self.events[-1]["message"])

    def test_actual_failed_initial_assessment_remains_an_error(self):
        self.tools.run_tests.return_value = ToolResult(False, "1 test failed.")
        with patch("engine.decide_next_action", return_value=AgentDecision("run_tests", "test")):
            with self.assertRaisesRegex(_Stop, "1 test failed"):
                self.workflow._loop(Mock(), self.tools, self.item)
        self.assertEqual("error", self.events[-1]["status"])

    def test_review_unavailable_stops_before_refresh_and_push(self):
        self.tools.address_review_comments.return_value = ToolResult(True, "updated")
        with self.assertRaisesRegex(_Warn, "Assessment unavailable"):
            self.workflow._address_review(self.tools, self.item, "test")
        self.assertEqual("warning", self.events[-1]["status"])
        self.tools.get_work_item.assert_not_called()
        self.tools.commit_and_push.assert_not_called()

    def test_failed_review_retries_but_unavailable_retry_stops_before_push(self):
        self.tools.address_review_comments.return_value = ToolResult(True, "updated")
        self.tools.get_work_item.return_value = self.item
        self.tools.run_tests.side_effect = [
            ToolResult(False, "1 test failed."),
            ToolResult(False, "Assessment unavailable.", warning=True),
        ]
        with self.assertRaisesRegex(_Warn, "Assessment unavailable"):
            self.workflow._address_review(self.tools, self.item, "test")
        self.assertEqual("warning", self.events[-1]["status"])
        self.tools.get_work_item.assert_called_once()
        self.tools.commit_and_push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
