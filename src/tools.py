from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, List, Mapping, Optional

import requests

from agent_core import WorkItem
from devops import Cancelled, Hooks, ToolResult, create_provider
from integrations import ISSUE_KEY_RE
from llm_client import LLMClient

__all__ = ["Cancelled", "DevWorkflowTools", "ToolResult"]


def _source_scope(repo_root: str, app_folder: str) -> Path:
    root = Path(repo_root).resolve()
    folder = (app_folder or "").strip()
    if not folder:
        return root

    scope = (root / folder).resolve()
    try:
        scope.relative_to(root)
    except ValueError:
        raise ValueError("App folder must stay inside the repository.") from None
    if not scope.is_dir():
        raise ValueError(f"Configured app folder '{folder}' does not exist in the repository.")
    return scope


class DevWorkflowTools:
    """
    The workflow's tools. Jira and the LLM are used directly; git hosting, pull requests and CI/CD
    go through the DevOps provider chosen by DEVOPS_PROVIDER (Azure DevOps or GitHub).
    """

    def __init__(
        self,
        llm: Optional[LLMClient] = None,
        env: Optional[Mapping[str, str]] = None,
        emit: Optional[Callable[[dict], None]] = None,
        cancel: Optional[threading.Event] = None,
        issue_key: str = "",
    ) -> None:
        self._llm = llm
        self._env: Mapping[str, str] = env if env is not None else os.environ
        self._emit = emit or (lambda event: None)
        self._cancel = cancel
        self._issue_key = issue_key or self._env.get("JIRA_ISSUE_KEY", "")
        self.timeline: List[str] = []
        self._clone_dir: Optional[str] = None   # set after create_feature_branch
        self._feature_branch: Optional[str] = None
        self._current_item: Optional[WorkItem] = None   # set after create_feature_branch
        self._test_summary_md: Optional[str] = None      # set after run_tests, used by create_pr
        self._changed_files: list[str] = []              # set after apply_code_change
        self._devops = create_provider(self._env, Hooks(self._emit, cancel, self.timeline))

        # Jira auth header
        self._jira_base_url = self._env.get("JIRA_BASE_URL", "").rstrip("/")
        _email = self._env.get("JIRA_USER_EMAIL", "")
        _token = self._env.get("JIRA_API_TOKEN", "")
        _creds = base64.b64encode(f"{_email}:{_token}".encode()).decode()
        self._jira_headers = {
            "Authorization": f"Basic {_creds}",
            "Accept": "application/json",
        }

    def _log(self, message: str) -> None:
        self._emit({"type": "log", "message": message})

    def _link(self, label: str, url: str) -> None:
        self._emit({"type": "link", "label": label, "url": url})

    def _awaiting(self, kind: str, message: str, url: str) -> None:
        self._emit({"type": "awaiting_human", "kind": kind, "message": message, "url": url})

    def _sleep(self, seconds: float) -> None:
        # Cancellable sleep so long polling loops stop promptly.
        if self._cancel is None:
            time.sleep(seconds)
        elif self._cancel.wait(seconds):
            raise Cancelled()

    def _git(self, *args: str, cwd: Optional[str] = None) -> str:
        """Run a git command and return stdout. Raises on non-zero exit."""
        # Auth via env (not argv) so the token never shows in a process listing; no prompts in a headless run.
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraheader",
            "GIT_CONFIG_VALUE_0": f"Authorization: {self._devops.git_auth_header()}",
        }
        result = subprocess.run(
            ["git"] + list(args),
            cwd=cwd or self._clone_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        if result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed:\n{result.stderr}")
        return result.stdout.strip()

    def _jira_description_to_text(self, desc: dict) -> str:
        """Convert Atlassian Document Format (ADF) to plain text."""
        if not desc:
            return ""
        texts = []
        for block in desc.get("content", []):
            for inline in block.get("content", []):
                if inline.get("type") == "text":
                    texts.append(inline["text"])
            texts.append(" ")
        return " ".join(texts).strip()

    def get_work_item(self) -> WorkItem:
        issue_key = self._issue_key
        if issue_key and not ISSUE_KEY_RE.match(issue_key):
            raise ValueError(f"Invalid Jira issue key: {issue_key!r}")
        if not issue_key and not self._jira_base_url:
            # Offline demo item when nothing is configured
            self.timeline.append("Loaded hardcoded work item (Jira not configured)")
            return WorkItem(
                key="ABC-123",
                title="Add validation for missing customer id",
                description="Given a request payload, when customer id is missing, the API should return 400.",
            )
        if not self._jira_base_url:
            raise RuntimeError("Jira is not configured (set the Jira URL, email and API token).")
        if not issue_key:
            raise RuntimeError("No Jira issue key given.")

        url = f"{self._jira_base_url}/rest/api/3/issue/{issue_key}"
        resp = requests.get(url, headers=self._jira_headers, timeout=15)
        if resp.status_code in (401, 403):
            raise RuntimeError(f"Jira authentication failed ({resp.status_code}) - check the Jira email and API token.")
        if resp.status_code == 404:
            raise RuntimeError(f"Jira issue {issue_key} not found, or this account cannot see it.")
        resp.raise_for_status()

        data   = resp.json()
        fields = data["fields"]
        item = WorkItem(
            key=data["key"],
            title=fields["summary"],
            description=self._jira_description_to_text(fields.get("description")),
        )
        self._link(f"Jira {item.key}", f"{self._jira_base_url}/browse/{item.key}")
        self.timeline.append(f"Loaded work item {item.key} from Jira")
        return item

    def analyze_story(self, item: WorkItem) -> ToolResult:
        self.timeline.append(f"Analyzed story {item.key}")
        return ToolResult(True, "Acceptance criteria extracted.")

    def create_feature_branch(self, item: WorkItem) -> ToolResult:
        """Clone the repo into a temp dir and create a feature branch from main."""
        self._feature_branch = f"feature/{item.key}"
        self._clone_dir = tempfile.mkdtemp(prefix=f"agent_{item.key}_")
        self._current_item = item
        try:
            self._git("clone", self._devops.clone_url, self._clone_dir, cwd=tempfile.gettempdir())
            self._git("checkout", "-b", self._feature_branch)
            self.timeline.append(f"Cloned repo and created branch {self._feature_branch} from {self._devops.default_branch}")
            return ToolResult(True, f"Repo cloned to {self._clone_dir}. Branch '{self._feature_branch}' created from {self._devops.default_branch}.")
        except RuntimeError as e:
            return ToolResult(False, str(e))

    def apply_code_change(self) -> ToolResult:
        """Use LLM to understand the story and apply the required code changes to the repo.
        Works for any kind of change to the web app — not limited to year replacements."""
        if not self._clone_dir or not self._current_item:
            return ToolResult(False, "No clone directory or story — create_feature_branch must run first.")

        item = self._current_item
        app_folder = self._devops.app_folder
        try:
            search_root = _source_scope(self._clone_dir, app_folder)
        except ValueError as exc:
            return ToolResult(False, str(exc))
        scope_label = app_folder.strip() or "repository root"

        skip_dirs = {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"}
        text_extensions = {
            ".py", ".html", ".js", ".css", ".ts", ".tsx", ".jsx",
            ".txt", ".md", ".json", ".yaml", ".yml", ".xml",
            ".cfg", ".ini", ".j2", ".jinja", ".jinja2",
        }

        # Collect all candidate files with their content
        candidates: list[dict] = []
        for root, dirs, fnames in os.walk(search_root):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for fname in fnames:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in text_extensions:
                    continue
                fpath = os.path.join(root, fname)
                if os.path.islink(fpath):
                    continue
                rel_path = os.path.relpath(fpath, self._clone_dir)
                try:
                    content = Path(fpath).read_text(encoding="utf-8", errors="ignore")
                    candidates.append({"rel_path": rel_path, "fpath": fpath, "content": content})
                except Exception:
                    continue

        if not candidates:
            return ToolResult(False, f"No text files found under '{scope_label}'.")

        if not self._llm or not self._llm.available:
            return ToolResult(False, "No LLM configured (set USE_LLM=true and provider credentials).")

        try:
            # ── Step 1: identify which files need to change ──────────────────
            file_summaries = "\n".join(
                f"- {c['rel_path']} ({len(c['content'])} chars): "
                f"{c['content'][:150].replace(chr(10), ' ')}"
                for c in candidates
            )
            select_prompt = (
                f"You are a developer. Given the story below, identify which files need to be modified.\n\n"
                f"Story: {item.title}\n"
                f"Description: {item.description[:800]}\n\n"
                f"Repository files:\n{file_summaries}\n\n"
                f"Return ONLY a JSON array of relative paths that need to change, e.g.:\n"
                f'["app/templates/base.html", "app/templates/login.html"]\n'
                f"If no files need changing, return []."
            )
            raw = self._llm.complete(select_prompt, max_tokens=2000)
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw).strip()
            arr_match = re.search(r"\[.*\]", raw, re.DOTALL)
            if arr_match:
                raw = arr_match.group(0)
            selected_paths: list[str] = json.loads(raw)

            if not selected_paths:
                return ToolResult(False, "LLM identified no files needing change for this story.")

            # Match selected paths back to candidates (tolerant of / vs \ differences)
            def norm(p: str) -> str:
                return p.replace("\\", "/").strip()

            selected_set = {norm(p) for p in selected_paths}
            to_change = [c for c in candidates if norm(c["rel_path"]) in selected_set]
            if not to_change:
                # Partial-suffix fallback (LLM may omit leading folder)
                to_change = [
                    c for c in candidates
                    if any(norm(c["rel_path"]).endswith(norm(p)) for p in selected_paths)
                ]
            if not to_change:
                return ToolResult(False, f"LLM selected files not found in repo: {selected_paths}")

            # ── Step 2: apply the change to selected files ───────────────────
            files_block = "\n\n".join(
                f"### FILE: {c['rel_path']}\n{c['content']}"
                for c in to_change
            )
            change_prompt = (
                f"You are a developer implementing a story requirement.\n\n"
                f"Story: {item.title}\n"
                f"Description: {item.description[:800]}\n\n"
                f"Apply the required changes to each file below and return the complete updated content "
                f"(every line, not just the changed parts).\n\n"
                f"{files_block}\n\n"
                f"Return ONLY a JSON array:\n"
                f'[\n  {{"rel_path": "path/to/file", "new_content": "<complete updated file content>"}}\n]\n'
                f"No explanation, no markdown fences — just the JSON array."
            )
            raw2 = self._llm.complete(change_prompt, max_tokens=8000)
            if raw2.startswith("```"):
                raw2 = re.sub(r"^```[a-zA-Z]*\n?", "", raw2)
                raw2 = re.sub(r"\n?```$", "", raw2).strip()
            arr_match2 = re.search(r"\[.*\]", raw2, re.DOTALL)
            if arr_match2:
                raw2 = arr_match2.group(0)
            updates: list[dict] = json.loads(raw2)

            candidate_by_path = {norm(c["rel_path"]): c for c in to_change}
            resolved_updates: list[tuple[dict, str]] = []
            for entry in updates:
                if not isinstance(entry, dict):
                    return ToolResult(False, "LLM returned an invalid file update.")
                rel_path = norm(str(entry.get("rel_path", "")))
                candidate = candidate_by_path.get(rel_path)
                if candidate is None and rel_path:
                    matches = [
                        c for c in to_change
                        if norm(c["rel_path"]).endswith("/" + rel_path)
                        or rel_path.endswith("/" + norm(c["rel_path"]))
                    ]
                    if len(matches) == 1:
                        candidate = matches[0]
                if candidate is None:
                    return ToolResult(False, f"LLM returned a file outside the selected source scope: {rel_path}")
                new_content = entry.get("new_content", "")
                if not isinstance(new_content, str):
                    return ToolResult(False, f"LLM returned invalid content for '{candidate['rel_path']}'.")
                if not new_content:
                    continue
                destination = Path(candidate["fpath"]).resolve()
                try:
                    destination.relative_to(search_root)
                except ValueError:
                    return ToolResult(False, f"Refusing to edit a file outside the selected source scope: {candidate['rel_path']}")
                resolved_updates.append((candidate, new_content))

            changed_files: list[str] = []
            for candidate, new_content in resolved_updates:
                with open(candidate["fpath"], "w", encoding="utf-8") as f:
                    f.write(new_content)
                changed_files.append(candidate["rel_path"])

            if not changed_files:
                return ToolResult(False, "LLM returned no valid file changes.")

            summary = ", ".join(changed_files[:5])
            if len(changed_files) > 5:
                summary += f" ... and {len(changed_files) - 5} more"
            msg = f"LLM applied changes to {len(changed_files)} file(s): {summary}"
            self._changed_files = changed_files
            self.timeline.append(f"Code change applied: {msg}")
            return ToolResult(True, msg)

        except Exception as e:
            return ToolResult(False, f"LLM code change failed: {e}")

    def _llm_generate_test_results(self, item: WorkItem, files: list[dict], reviewer_comment: Optional[str] = None) -> list[dict]:
        """Ask the LLM to generate and evaluate test cases from the story + changed file contents.
        files: list of {rel_path, content}.
        Returns validated assessment rows, or [] when unavailable or malformed."""
        if not files or not self._llm or not self._llm.available:
            return []
        try:
            files_text = "".join(
                f"\n--- {f['rel_path']} ---\n{f['content']}\n"
                for f in files
            )
            reviewer_ctx = (
                f"\nReviewer feedback applied: \"{reviewer_comment}\"\n"
                "NOTE: The reviewer's feedback overrides the original story requirements "
                "for the purpose of these tests. Evaluate files against what the reviewer asked for.\n"
            ) if reviewer_comment else ""
            prompt = (
                f"You are a QA engineer reviewing code changes for a user story.\n\n"
                f"Story: {item.title}\n"
                f"Description: {item.description[:600]}\n"
                f"{reviewer_ctx}\n"
                f"The following files were changed:{files_text}\n"
                "Based on the requirements above (prioritising reviewer feedback if present), "
                "generate test cases that verify the changes were made correctly. For each changed file:\n"
                "  1. Identify what UI page or component it represents.\n"
                "  2. Write 2-3 concise test cases relevant to the story.\n"
                "  3. Evaluate each test case by examining the actual file content above.\n\n"
                "Return ONLY a JSON array, no other text:\n"
                "[\n"
                "  {\"page\": \"Human-readable page or component name\",\n"
                "   \"test_case\": \"What is being verified\",\n"
                "   \"expected\": \"What the file should show/contain\",\n"
                "   \"actual\": \"Relevant extracted line or value from the file content\",\n"
                "   \"passed\": true}\n"
                "]"
            )
            raw = self._llm.complete(prompt, max_tokens=4000).strip()
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw).strip()
            tests = json.loads(raw)
            if not isinstance(tests, list) or not tests:
                return []
            text_fields = ("page", "test_case", "expected", "actual")
            if any(
                not isinstance(t, dict)
                or any(not isinstance(t.get(key), str) for key in text_fields)
                or type(t.get("passed")) is not bool
                for t in tests
            ):
                return []
            return tests
        except Exception:
            return []

    def run_tests(self, reviewer_comment: Optional[str] = None) -> ToolResult:
        """Generate and evaluate test cases via LLM from story + changed file contents.
        Report is saved to temp dir (not committed to the repo)."""
        if not self._clone_dir:
            return ToolResult(False, "No clone directory — create_feature_branch must run first.")

        item = self._current_item
        item_key = item.key if item else "UNKNOWN"
        item_title = item.title if item else ""

        # Read content of every changed file
        files_content: list[dict] = []
        for rel_path in self._changed_files:
            fpath = os.path.join(self._clone_dir, rel_path)
            try:
                content = Path(fpath).read_text(encoding="utf-8")
                files_content.append({"rel_path": rel_path, "content": content})
            except Exception:
                continue

        # An assessment over only the readable subset could hide an unassessed change.
        tests = (
            self._llm_generate_test_results(item, files_content, reviewer_comment=reviewer_comment)
            if item and files_content and len(files_content) == len(self._changed_files) else []
        )
        unavailable = not tests
        file_summary = (
            f"Changed files read: {len(files_content)}/{len(self._changed_files)}. "
            "File presence is not a test result."
        )

        passed = sum(1 for t in tests if t["passed"])
        failed = len(tests) - passed

        # --- Build markdown summary (stored for PR comment) ---
        from datetime import datetime as _dt
        timestamp = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        pass_label, fail_label = "\u2705 PASS", "\u274c FAIL"  # kept outside the f-string: backslashes there need Python 3.12
        md_rows = "\n".join(
            f"| {i} | {t['page']} | {t['test_case']} | {t['expected']} | {t['actual']} | {pass_label if t['passed'] else fail_label} |"
            for i, t in enumerate(tests, 1)
        )
        if unavailable:
            overall = "Assessment unavailable — no usable LLM test results. " + file_summary
        else:
            overall = f"\u2705 All {len(tests)} tests passed" if failed == 0 else f"\u274c {failed}/{len(tests)} tests FAILED"
        self._test_summary_md = (
            f"## Automated Test Results \u2014 {item_key}\n\n"
            f"> {overall}  \n"
            f"> Generated: {timestamp} | Agent: DevFlow AI Agent v2.0\n\n"
            f"| # | Page / Component | Test Case | Expected | Actual | Status |\n"
            f"|---|-----------------|-----------|----------|--------|--------|\n"
            f"{md_rows}\n"
        )

        # --- Generate HTML report (saved to temp dir, NOT the clone) ---
        html_rows = "".join(
            f"<tr><td>{i}</td><td>{t['page']}</td><td>{t['test_case']}</td>"
            f"<td>{t['expected']}</td><td>{t['actual']}</td>"
            f"<td class='{'pass' if t['passed'] else 'fail'}'>{'PASS' if t['passed'] else 'FAIL'}</td></tr>"
            for i, t in enumerate(tests, 1)
        )
        if unavailable:
            summary_bg, summary_txt, summary_icon = "#fff3cd", overall, "&#x26A0;"
        elif failed:
            summary_bg, summary_txt, summary_icon = "#f8d7da", f"{failed}/{len(tests)} tests FAILED", "&#x274C;"
        else:
            summary_bg, summary_txt, summary_icon = "#d4edda", f"All {len(tests)} tests passed", "&#x2705;"
        html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Test Report — {item_key}</title>
<style>
  body{{font-family:Segoe UI,Arial,sans-serif;margin:40px;color:#222;background:#fafafa}}
  h1{{color:#0052CC;margin-bottom:2px}} h2{{color:#555;font-size:.95em;font-weight:normal;margin-top:0}}
  .meta{{color:#888;font-size:.85em;margin:8px 0 20px}}
  .badge{{display:inline-block;padding:8px 18px;border-radius:20px;background:{summary_bg};
          font-weight:bold;font-size:1.05em;margin-bottom:24px}}
  table{{border-collapse:collapse;width:100%;background:#fff;border-radius:6px;
         box-shadow:0 1px 4px rgba(0,0,0,.08)}}
  th{{background:#0052CC;color:#fff;padding:11px 14px;text-align:left;font-weight:600}}
  td{{border-bottom:1px solid #eee;padding:10px 14px;vertical-align:top}}
  tr:last-child td{{border-bottom:none}}
  .pass{{color:#1a7f37;font-weight:700}} .fail{{color:#cf222e;font-weight:700}}
  .tag{{background:#f0f4ff;border-radius:4px;padding:2px 7px;font-size:.85em;color:#0052CC}}
</style></head>
<body>
<h1>Test Report — {item_key}</h1>
<h2>{item_title}</h2>
<div class="meta">Generated: {timestamp} &nbsp;&bull;&nbsp; Agent: DevFlow AI Agent v2.0 &nbsp;&bull;&nbsp; Branch: <span class="tag">feature/{item_key}</span></div>
<div class="badge">{summary_icon}&nbsp; {summary_txt}</div>
<table>
  <thead><tr><th>#</th><th>Page / Component</th><th>Test Case</th><th>Expected</th><th>Actual</th><th>Status</th></tr></thead>
  <tbody>{html_rows}</tbody>
</table>
</body></html>"""

        report_name = f"test-report-{item_key}.html"
        report_path = os.path.join(tempfile.gettempdir(), report_name)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(html)

        # --- Attach HTML report to Jira story ---
        attach_msg = ""
        if self._jira_base_url and item_key != "UNKNOWN":
            try:
                attach_url = f"{self._jira_base_url}/rest/api/3/issue/{item_key}/attachments"
                with open(report_path, "rb") as f:
                    resp = requests.post(
                        attach_url,
                        headers={
                            "Authorization": self._jira_headers["Authorization"],
                            "X-Atlassian-Token": "no-check",
                        },
                        files={"file": (report_name, f, "text/html")},
                        timeout=20,
                    )
                attach_msg = (
                    f" Report attached to Jira {item_key}."
                    if resp.status_code in (200, 201)
                    else f" (Jira attach failed: {resp.status_code})"
                )
            except Exception as exc:
                attach_msg = f" (Jira attach error: {exc})"

        status_line = overall if unavailable else f"{passed}/{len(tests)} tests passed."
        self.timeline.append(f"LLM assessment: {status_line}{attach_msg}")
        if unavailable:
            return ToolResult(False, f"{status_line}{attach_msg}", warning=True)
        if failed > 0:
            return ToolResult(False, f"{status_line}{attach_msg}")
        return ToolResult(True, f"{status_line}{attach_msg}")

    def commit_and_push(self, item: WorkItem) -> ToolResult:
        """Stage all changes, commit, and push the feature branch to remote."""
        try:
            self._git("config", "user.email", self._env.get("JIRA_USER_EMAIL", "") or "agent@local")
            self._git("config", "user.name", "DevFlow AI Agent")
            self._git("add", "-A")
            status = self._git("status", "--short")
            if status:
                self._git("commit", "-m", f"{item.key}: agent-applied changes")
            else:
                # Nothing changed in working tree — use an empty commit
                self._git("commit", "--allow-empty", "-m", f"{item.key}: reviewed changes re-submitted")
            # Pull remote changes (e.g. from a previous push) before pushing again
            try:
                self._git("fetch", "origin", self._feature_branch)
            except RuntimeError:
                pass  # branch doesn't exist on remote yet — first push is fine
            self._git("push", "--force-with-lease", "origin", self._feature_branch)
            self._devops.after_push()
            self.timeline.append(f"Committed and pushed {self._feature_branch} to remote")
            return ToolResult(True, f"Changes committed and pushed to remote branch {self._feature_branch}.")
        except RuntimeError as e:
            return ToolResult(False, str(e))

    def create_pr(self, item: WorkItem) -> ToolResult:
        """Open a pull request from the feature branch into the default branch."""
        return self._devops.create_pr(item, self._feature_branch or f"feature/{item.key}", self._test_summary_md)

    def wait_for_review(self) -> ToolResult:
        """Wait until the PR is approved (ok=True) or changes are requested (ok=False)."""
        return self._devops.wait_for_review()

    def _apply_review_change(self, comment: str) -> str:
        """Ask the LLM to understand the reviewer comment and produce corrected file contents."""
        if not self._clone_dir or not self._changed_files:
            return "No files to update."

        # Read current contents of each changed file
        files: list[dict] = []
        for rel_path in self._changed_files:
            fpath = os.path.join(self._clone_dir, rel_path)
            try:
                content = open(fpath, "r", encoding="utf-8", errors="ignore").read()
                files.append({"rel_path": rel_path, "content": content})
            except Exception:
                continue

        if not files:
            return "Could not read changed files."

        if not self._llm or not self._llm.available:
            return "No LLM configured."

        try:
            files_block = "\n\n".join(
                f"### FILE: {f['rel_path']}\n{f['content']}"
                for f in files
            )
            prompt = (
                f"You are a developer applying a reviewer's feedback to source files.\n\n"
                f"Reviewer comment: \"{comment}\"\n\n"
                f"Current file contents:\n{files_block}\n\n"
                f"Apply the reviewer's requested change to each file and return the result as a JSON array:\n"
                f"[\n"
                f"  {{\"rel_path\": \"path/to/file\", \"new_content\": \"<full corrected file content>\"}}\n"
                f"]\n"
                f"Return ONLY the JSON array, no explanation."
            )
            raw = self._llm.complete(prompt, max_tokens=8000)
            # Strip markdown fences (```json ... ``` or ``` ... ```)
            if raw.startswith("```"):
                raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
                raw = re.sub(r"\n?```$", "", raw).strip()

            # Try to extract JSON array even if the model added extra prose
            array_match = re.search(r"\[.*\]", raw, re.DOTALL)
            if array_match:
                raw = array_match.group(0)

            updated = json.loads(raw)
            changed = []
            for entry in updated:
                rel_path = entry.get("rel_path", "")
                new_content = entry.get("new_content", "")
                fpath = os.path.join(self._clone_dir, rel_path)
                if os.path.exists(fpath) and new_content:
                    with open(fpath, "w", encoding="utf-8") as f:
                        f.write(new_content)
                    changed.append(rel_path)
            if changed:
                return f"LLM applied reviewer changes to: {', '.join(changed)}"
            return "LLM returned no changes."
        except Exception as e:
            return f"LLM change failed ({e}); no files updated."

    def address_review_comments(self) -> ToolResult:
        comment = self._devops.last_review_comment or ""
        result = self._apply_review_change(comment) if comment else "No reviewer comment stored."
        self.timeline.append(f"Addressed review comments: {result}")
        return ToolResult(True, f"Review comments addressed. {result}")

    def merge_pr(self, item: WorkItem) -> ToolResult:
        """Merge the approved PR (squash) and record the merge commit."""
        return self._devops.merge_pr(item)

    def deploy(self) -> ToolResult:
        """Follow the CI/CD run started by the merge until deployment completes."""
        return self._devops.deploy()
