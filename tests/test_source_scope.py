import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_core import WorkItem
from tools import DevWorkflowTools, _source_scope


class StubLLM:
    available = True

    def __init__(self, selected_path: str, updated_path: str) -> None:
        self.selected_path = selected_path
        self.updated_path = updated_path
        self.prompts: list[str] = []

    def complete(self, prompt: str, max_tokens: int = 1000) -> str:
        self.prompts.append(prompt)
        if len(self.prompts) == 1:
            return json.dumps([self.selected_path])
        return json.dumps([{"rel_path": self.updated_path, "new_content": "updated"}])


class SourceScopeTests(unittest.TestCase):
    def test_blank_and_dot_resolve_to_repository_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()

            self.assertEqual(_source_scope(temp_dir, ""), root)
            self.assertEqual(_source_scope(temp_dir, "."), root)

    def test_explicit_folder_resolves_within_repository(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            app = root / "app"
            app.mkdir()

            self.assertEqual(_source_scope(temp_dir, "app"), app.resolve())

    def test_missing_or_outside_folder_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaisesRegex(ValueError, "does not exist"):
                _source_scope(temp_dir, "missing")
            with self.assertRaisesRegex(ValueError, "inside the repository"):
                _source_scope(temp_dir, "../outside")

    def _tools(self, root: Path, app_folder: str, selected: str, updated: str) -> tuple[DevWorkflowTools, StubLLM]:
        llm = StubLLM(selected, updated)
        tools = DevWorkflowTools.__new__(DevWorkflowTools)
        tools._clone_dir = str(root)
        tools._current_item = WorkItem("DEMO-1", "Change source", "Update the selected source file.")
        tools._devops = SimpleNamespace(app_folder=app_folder)
        tools._llm = llm
        tools._changed_files = []
        tools.timeline = []
        tools._emit = lambda event: None
        return tools, llm

    def test_blank_folder_exposes_repository_root_to_llm(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "app").mkdir()
            (root / "services").mkdir()
            (root / "app" / "main.py").write_text("app", encoding="utf-8")
            (root / "services" / "shared.py").write_text("shared", encoding="utf-8")
            tools, llm = self._tools(root, "", "services/shared.py", "services/shared.py")

            result = tools.apply_code_change()

            self.assertTrue(result.ok, result.message)
            self.assertIn("app/main.py", llm.prompts[0])
            self.assertIn("services/shared.py", llm.prompts[0])
            self.assertEqual((root / "services" / "shared.py").read_text(encoding="utf-8"), "updated")

    def test_explicit_folder_limits_llm_and_edits_to_that_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "app").mkdir()
            (root / "services").mkdir()
            (root / "app" / "main.py").write_text("app", encoding="utf-8")
            (root / "services" / "shared.py").write_text("shared", encoding="utf-8")
            tools, llm = self._tools(root, "app", "app/main.py", "app/main.py")

            result = tools.apply_code_change()

            self.assertTrue(result.ok, result.message)
            self.assertIn("app/main.py", llm.prompts[0])
            self.assertNotIn("services/shared.py", llm.prompts[0])
            self.assertEqual((root / "app" / "main.py").read_text(encoding="utf-8"), "updated")
            self.assertEqual((root / "services" / "shared.py").read_text(encoding="utf-8"), "shared")

    def test_model_cannot_write_outside_explicit_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "app").mkdir()
            (root / "services").mkdir()
            (root / "app" / "main.py").write_text("app", encoding="utf-8")
            outside = root / "services" / "shared.py"
            outside.write_text("shared", encoding="utf-8")
            tools, _ = self._tools(root, "app", "app/main.py", "services/shared.py")

            result = tools.apply_code_change()

            self.assertFalse(result.ok)
            self.assertIn("outside the selected source scope", result.message)
            self.assertEqual(outside.read_text(encoding="utf-8"), "shared")


if __name__ == "__main__":
    unittest.main()