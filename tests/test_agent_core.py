import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_core import WorkItem, decide_next_action


class StubLLM:
    def __init__(self, available: bool, response: str = "") -> None:
        self.available = available
        self.response = response
        self.prompt = ""
        self.max_tokens = 0

    def complete(self, prompt: str, max_tokens: int = 1000) -> str:
        self.prompt = prompt
        self.max_tokens = max_tokens
        return self.response


class AgentCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.item = WorkItem("DEMO-1", "Add a task endpoint", "Update task completion state.")

    def test_fallback_starts_workflow_and_stays_at_done(self) -> None:
        llm = StubLLM(available=False)

        first = decide_next_action(llm, self.item, [])
        final = decide_next_action(llm, self.item, ["done"] * 100)

        self.assertEqual(first.action, "analyze_story")
        self.assertEqual(final.action, "done")

    def test_model_receives_recent_history_and_full_step_count(self) -> None:
        llm = StubLLM(True, '{"action":"create_pr","reason":"Changes are ready."}')
        history = [f"step-{number}" for number in range(15)]

        decision = decide_next_action(llm, self.item, history)
        prompt = json.loads(llm.prompt)

        self.assertEqual(decision.action, "create_pr")
        self.assertEqual(prompt["completed_actions"], history[-12:])
        self.assertEqual(prompt["total_steps_done"], 15)
        self.assertEqual(llm.max_tokens, 2000)

    def test_empty_model_response_recovers_from_review_state(self) -> None:
        llm = StubLLM(True)

        decision = decide_next_action(llm, self.item, ["wait_for_review:changes_requested"])

        self.assertEqual(decision.action, "address_review_comments")


if __name__ == "__main__":
    unittest.main()