from __future__ import annotations

import threading
from typing import Callable, Mapping, Optional

from agent_core import WorkItem, decide_next_action
from llm_client import LLMClient
from tools import Cancelled, DevWorkflowTools, ToolResult

Emit = Callable[[dict], None]

# Guards against an LLM that keeps picking actions forever.
MAX_STEPS = 40


class _Stop(Exception):
    """A step failed; end the run."""


class _Warn(Exception):
    """Not a failure, but nothing more can be done automatically; end the run with a warning."""


class Workflow:
    """Runs the delivery workflow and reports progress as structured events."""

    def __init__(
        self,
        env: Mapping[str, str],
        issue_key: str,
        emit: Emit,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        self._emit = emit
        self._cancel = cancel or threading.Event()
        self._issue_key = issue_key
        self._env = env
        self._step = 0
        self._open: Optional[str] = None
        self.tools: Optional[DevWorkflowTools] = None

    def _tool_emit(self, event: dict) -> None:
        self._emit({**event, "step": self._step})

    def _run_step(
        self,
        action: str,
        reason: str,
        fn: Callable[[], ToolResult],
        status_of: Callable[[ToolResult], str] = lambda r: "success" if r.ok else "error",
    ) -> ToolResult:
        if self._cancel.is_set():
            raise Cancelled()
        if self._step >= MAX_STEPS:
            raise _Stop(f"Stopped after {MAX_STEPS} steps without finishing.")
        self._step += 1
        self._open = action
        self._emit({"type": "step_started", "step": self._step, "action": action, "reason": reason})
        result = fn()
        status = status_of(result)
        self._emit({
            "type": "step_finished", "step": self._step, "action": action,
            "status": status, "message": result.message,
        })
        self._open = None
        if status == "error":
            raise _Stop(f"Step '{action}' failed: {result.message}")
        return result

    def run(self) -> str:
        status, message = "failed", ""
        try:
            llm = LLMClient(self._env, quiet=True)
            self.tools = tools = DevWorkflowTools(
                llm, env=self._env, emit=self._tool_emit, cancel=self._cancel, issue_key=self._issue_key
            )
            self._emit({
                "type": "run_started",
                "issue_key": self._issue_key,
                "llm": f"{llm.provider}: {llm.model}" if llm.available else "none (demo sequence)",
            })

            holder: dict = {}

            def load() -> ToolResult:
                holder["item"] = tools.get_work_item()
                item = holder["item"]
                return ToolResult(True, f"{item.key}: {item.title}")

            self._run_step("load_story", "Fetch the story from Jira.", load)
            item: WorkItem = holder["item"]
            self._loop(llm, tools, item)
            status, message = "success", "Workflow finished."
        except Cancelled:
            status, message = "cancelled", "Run cancelled."
            self._close_open("cancelled", message)
        except _Stop as e:
            message = str(e)
        except _Warn as e:
            status, message = "warning", str(e)
        except Exception as e:
            message = f"{type(e).__name__}: {e}"
            self._close_open("error", message)
        self._emit({
            "type": "run_finished",
            "status": status,
            "message": message,
            "timeline": list(self.tools.timeline) if self.tools else [],
        })
        return status

    def _close_open(self, status: str, message: str) -> None:
        # An exception interrupted a step; mark it so the UI doesn't show it spinning.
        if self._open:
            self._emit({
                "type": "step_finished", "step": self._step, "action": self._open,
                "status": status, "message": message,
            })
            self._open = None

    def _loop(self, llm: LLMClient, tools: DevWorkflowTools, item: WorkItem) -> None:
        completed: list[str] = []
        while True:
            if self._cancel.is_set():
                raise Cancelled()
            decision = decide_next_action(llm, item, completed)
            action, reason = decision.action, decision.reason

            if action == "done":
                return
            if action == "analyze_story":
                self._run_step(action, reason, lambda: tools.analyze_story(item))
            elif action == "create_feature_branch":
                self._run_step(action, reason, lambda: tools.create_feature_branch(item))
            elif action == "apply_code_change":
                self._run_step(action, reason, tools.apply_code_change)
            elif action == "run_tests":
                self._run_assessment(action, reason, tools.run_tests)
            elif action == "commit_and_push":
                self._run_step(action, reason, lambda: tools.commit_and_push(item))
            elif action == "create_pr":
                self._run_step(action, reason, lambda: tools.create_pr(item))
            elif action == "wait_for_review":
                # CHANGES_REQUESTED is a normal outcome; anything else that fails is a real error.
                def review_status(r: ToolResult) -> str:
                    if r.ok:
                        return "success"
                    return "warning" if r.message.startswith("CHANGES_REQUESTED") else "error"

                result = self._run_step(action, reason, tools.wait_for_review, review_status)
                completed.append("wait_for_review:approved" if result.ok else "wait_for_review:changes_requested")
                continue
            elif action == "address_review_comments":
                item = self._address_review(tools, item, reason)
                completed.extend(["address_review_comments", "run_tests", "commit_and_push"])
                continue
            elif action == "merge_pr":
                self._run_step(action, reason, lambda: tools.merge_pr(item))
            elif action == "deploy":
                def deploy_status(r: ToolResult) -> str:
                    if r.ok:
                        return "success"
                    return "warning" if r.warning else "error"

                result = self._run_step(action, reason, tools.deploy, deploy_status)
                if not result.ok:
                    raise _Warn(result.message.splitlines()[0])
            else:
                raise _Stop(f"Unknown action from the LLM: {action!r}")
            completed.append(action)

    def _run_assessment(
        self, action: str, reason: str, fn: Callable[[], ToolResult],
        *, retry_failed: bool = False,
    ) -> ToolResult:
        result = self._run_step(
            action, reason, fn,
            lambda r: "success" if r.ok else "warning" if (r.warning or retry_failed) else "error",
        )
        if result.warning and not result.ok:
            # No evidence is not a failed test that a story refresh can fix.
            raise _Warn(result.message)
        return result

    def _address_review(self, tools: DevWorkflowTools, item: WorkItem, reason: str) -> WorkItem:
        # After a review round, tests and push always follow so the reviewer's vote gets reset.
        self._run_step("address_review_comments", reason, tools.address_review_comments)

        tests = self._run_assessment(
            "run_tests", "Re-run tests after addressing review comments.",
            tools.run_tests, retry_failed=True,
        )
        if not tests.ok:
            # Reviewer feedback may contradict the story; refresh it in case it was updated.
            refreshed: dict = {}

            def refresh() -> ToolResult:
                refreshed["item"] = tools.get_work_item()
                tools._current_item = refreshed["item"]
                return ToolResult(True, "Story refreshed from Jira.")

            self._run_step(
                "refresh_story", "Tests failed - re-fetch the story in case requirements changed.", refresh
            )
            item = refreshed["item"]
            self._run_assessment("run_tests", "Retry tests with the refreshed story.", tools.run_tests)

        self._run_step(
            "commit_and_push", "Push the updated changes to the same feature branch.",
            lambda: tools.commit_and_push(item),
        )
        return item
