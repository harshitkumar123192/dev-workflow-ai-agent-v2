import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from runs import Run, RunManager


class FakeStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def effective_env(self) -> dict[str, str]:
        return {}

    def secret_values(self, env: dict[str, str]) -> list[str]:
        return ["test-secret"]


class SuccessfulWorkflow:
    def __init__(self, env, issue_key, emit, cancel) -> None:
        self.emit = emit

    def run(self) -> str:
        self.emit({"type": "log", "message": "token test-secret"})
        self.emit({"type": "run_finished", "status": "success", "message": "Done", "timeline": []})
        return "success"


class RunHistoryTests(unittest.TestCase):
    def test_finished_runs_restore_with_redacted_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch("runs.Workflow", SuccessfulWorkflow):
            store = FakeStore(Path(temp_dir))
            manager = RunManager(store)
            started = manager.start("KAN-4")
            deadline = time.monotonic() + 5
            while not started.finished and time.monotonic() < deadline:
                time.sleep(0.01)

            self.assertTrue(started.finished)
            restored = RunManager(store).get(started.id)

            self.assertIsNotNone(restored)
            self.assertEqual(restored.status, "success")
            self.assertIn("token ***", restored.events[0]["message"])

    def test_unfinished_runs_are_marked_interrupted_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = FakeStore(Path(temp_dir))
            manager = RunManager(store)
            run = Run("KAN-5")
            manager._history.create(run)

            restored = RunManager(store).get(run.id)

            self.assertIsNotNone(restored)
            self.assertEqual(restored.status, "interrupted")
            self.assertEqual(restored.events[-1]["type"], "run_finished")

    def test_history_cannot_be_cleared_while_a_run_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = RunManager(FakeStore(Path(temp_dir)))
            run = Run("KAN-6")
            manager._history.create(run)
            manager._runs[run.id] = run

            with self.assertRaisesRegex(RuntimeError, "active runs"):
                manager.clear_history()

            run.status = "success"
            self.assertEqual(manager.clear_history(), 1)
            self.assertEqual(manager.list(), [])

    def test_retention_keeps_latest_25_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch("runs.Workflow", SuccessfulWorkflow):
            store = FakeStore(Path(temp_dir))
            manager = RunManager(store)
            for number in range(25):
                run = Run(f"DEMO-{number}", status="success", started_at=float(number))
                manager._history.create(run)
                manager._runs[run.id] = run

            newest = manager.start("DEMO-25")
            deadline = time.monotonic() + 5
            while not newest.finished and time.monotonic() < deadline:
                time.sleep(0.01)
            restored = RunManager(store).list()
            issue_keys = {run.issue_key for run in restored}

            self.assertEqual(len(restored), 25)
            self.assertNotIn("DEMO-0", issue_keys)
            self.assertIn("DEMO-25", issue_keys)


if __name__ == "__main__":
    unittest.main()