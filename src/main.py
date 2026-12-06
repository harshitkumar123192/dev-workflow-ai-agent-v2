from __future__ import annotations

import os
import threading

from dotenv import load_dotenv

from engine import Workflow

_ICONS = {"success": "OK  ", "error": "FAIL", "warning": "WARN", "cancelled": "STOP"}


def _print_event(e: dict) -> None:
    kind = e["type"]
    if kind == "run_started":
        print(f"Story: {e['issue_key'] or '(demo)'} | LLM: {e['llm']}")
    elif kind == "step_started":
        print(f"\nStep {e['step']}: {e['action']}\nReason : {e['reason']}")
    elif kind == "step_finished":
        print(f"  [{_ICONS.get(e['status'], e['status'])}] {e['message']}")
    elif kind == "log":
        print(f"  {e['message']}")
    elif kind == "link":
        print(f"  Link: {e['label']} -> {e['url']}")
    elif kind == "awaiting_human":
        print(f"  ACTION NEEDED: {e['message']}\n    {e['url']}")
    elif kind == "run_finished":
        print(f"\nRun {e['status']}: {e['message']}\nTimeline:")
        for line in e["timeline"]:
            print(f"- {line}")


def run_learning_agent() -> None:
    load_dotenv()
    Workflow(dict(os.environ), os.getenv("JIRA_ISSUE_KEY", ""), _print_event, threading.Event()).run()


if __name__ == "__main__":
    run_learning_agent()
