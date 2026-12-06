from __future__ import annotations

import json
from dataclasses import dataclass

from llm_client import LLMClient


@dataclass
class WorkItem:
    key: str
    title: str
    description: str


@dataclass
class AgentDecision:
    action: str
    reason: str


def decide_next_action(
    llm: LLMClient,
    work_item: WorkItem,
    completed_actions: list[str],
) -> AgentDecision:
    # ── LEARNING NOTE ────────────────────────────────────────────────────
    # LLMs are stateless: every call starts with zero memory.
    # If we only pass "current_step: 8" the model guesses what happened
    # in steps 1-7 and loops.  The fix is to pass the full history of
    # completed actions so the model always knows exactly where we are.
    # This is the #1 rule of agent design.
    # ─────────────────────────────────────────────────────────────────────

    # Safe fallback path lets you run and learn without API keys.
    if not llm.available:
        # Simulates a realistic one-round-of-review cycle:
        # PR is created → reviewer requests a change → rework → re-review → approve → merge → deploy
        fallback = [
            AgentDecision("analyze_story", "Understand acceptance criteria."),
            AgentDecision("create_feature_branch", "Create feature branch from main."),
            AgentDecision("apply_code_change", "Implement the required change on the feature branch."),
            AgentDecision("run_tests", "Run pytest to validate the change before pushing."),
            AgentDecision("commit_and_push", "Commit changes and push feature branch to remote."),
            AgentDecision("create_pr", "Open PR from feature branch into main and request review."),
            AgentDecision("wait_for_review", "Pause until reviewer approves or requests changes."),
            AgentDecision("address_review_comments", "Reviewer left comments — fix the code and push again."),
            AgentDecision("run_tests", "Re-run tests after addressing review comments."),
            AgentDecision("commit_and_push", "Push updated changes to the same feature branch."),
            AgentDecision("wait_for_review", "Wait for reviewer to re-examine and approve."),
            AgentDecision("merge_pr", "PR approved — merge feature branch into main."),
            AgentDecision("deploy", "Find the pipeline run triggered by the merge, wait for DEV approval and completion."),
            AgentDecision("done", "Work item complete."),
        ]
        return fallback[min(len(completed_actions), len(fallback) - 1)]

    prompt = {
        "story": {
            "key":         work_item.key,
            "title":       work_item.title,
            "description": work_item.description,
        },
        # Keep only the last 12 completed actions to stay within token limits.
        # Earlier history is summarised implicitly by what remains.
        "completed_actions": completed_actions[-12:],
        "total_steps_done": len(completed_actions),
        "valid_next_actions": [
            "analyze_story",
            "create_feature_branch",
            "apply_code_change",
            "run_tests",
            "commit_and_push",
            "create_pr",
            "wait_for_review",
            "address_review_comments",
            "merge_pr",
            "deploy",
            "done",
        ],
        "instruction": (
            "You are a software delivery agent.  "
            "Look at completed_actions and pick the single best NEXT action "
            "from valid_next_actions.  "
            "Never repeat an action already in completed_actions unless "
            "address_review_comments or run_tests are genuinely needed again after a review round.  "
            "Return ONLY a JSON object with two keys: action and reason.  "
            "No markdown, no extra text."
        ),
    }

    # Generous budget: thinking models spend max_tokens on reasoning before the answer.
    raw = llm.complete(json.dumps(prompt), max_tokens=2000)
    if not raw:
        # LLM returned empty content (token limit hit) — infer next action from history
        last = completed_actions[-1] if completed_actions else ""
        if "wait_for_review:changes_requested" in last:
            return AgentDecision("address_review_comments", "Reviewer requested changes.")
        if "address_review_comments" in last:
            return AgentDecision("run_tests", "Re-run tests after addressing review comments.")
        if "run_tests" in last and "commit_and_push" not in completed_actions[-2:]:
            return AgentDecision("commit_and_push", "Commit and push after tests passed.")
        if "commit_and_push" in last:
            return AgentDecision("wait_for_review", "Wait for reviewer response.")
        if "wait_for_review:approved" in last:
            return AgentDecision("merge_pr", "PR approved — merge.")
        return AgentDecision("done", "Fallback: workflow complete.")
    # Strip markdown code fences if the model wraps its JSON
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    parsed = json.loads(raw)
    return AgentDecision(action=parsed["action"], reason=parsed["reason"])
