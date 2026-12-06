from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, List, Mapping, Optional

from agent_core import WorkItem

DEVOPS_DEFAULT = "azure_devops"


class Cancelled(Exception):
    """Raised inside a tool when the user cancels the run."""


@dataclass
class ToolResult:
    ok: bool
    message: str
    warning: bool = False  # with ok=False: not an error, the run ends with a warning


@dataclass
class Hooks:
    """What a provider needs from the running workflow: progress events, cancellable sleep, the shared timeline."""
    emit: Callable[[dict], None]
    cancel: Optional[threading.Event]
    timeline: List[str]


class DevOpsProvider(ABC):
    """Git hosting, pull requests and CI/CD for one platform. The workflow only talks to this interface."""

    label = ""
    clone_url = ""
    default_branch = "main"
    app_folder = ""

    def __init__(self, env: Mapping[str, str], hooks: Hooks) -> None:
        self._env = env
        self._hooks = hooks
        self.timeline = hooks.timeline
        self.last_review_comment: Optional[str] = None
        self._pr_id: Optional[int] = None
        self._feature_branch: Optional[str] = None
        self._merge_commit: Optional[str] = None  # set by merge_pr: the commit the merge created
        self._merge_branch: Optional[str] = None  # set by merge_pr: branch that commit is on

    def _log(self, message: str) -> None:
        self._hooks.emit({"type": "log", "message": message})

    def _link(self, label: str, url: str) -> None:
        self._hooks.emit({"type": "link", "label": label, "url": url})

    def _awaiting(self, kind: str, message: str, url: str) -> None:
        self._hooks.emit({"type": "awaiting_human", "kind": kind, "message": message, "url": url})

    def _sleep(self, seconds: float) -> None:
        # Cancellable sleep so long polling loops stop promptly.
        if self._hooks.cancel is None:
            time.sleep(seconds)
        elif self._hooks.cancel.wait(seconds):
            raise Cancelled()

    def _minutes(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self._env.get(key) or default)
        except ValueError:
            value = default
        return max(low, min(high, value))

    @abstractmethod
    def git_auth_header(self) -> str:
        """Value of the HTTP Authorization header git must send to clone and push."""

    @abstractmethod
    def create_pr(self, item: WorkItem, feature_branch: str, test_summary_md: Optional[str]) -> ToolResult: ...

    def after_push(self) -> None:
        """Called after every push to the feature branch."""

    @abstractmethod
    def wait_for_review(self) -> ToolResult:
        """ok=True when approved; ok=False with a message starting 'CHANGES_REQUESTED' when changes are requested."""

    @abstractmethod
    def merge_pr(self, item: WorkItem) -> ToolResult: ...

    @abstractmethod
    def deploy(self) -> ToolResult: ...


def provider_name(env: Mapping[str, str]) -> str:
    """The chosen provider, or one inferred from existing settings, or '' when nothing is selected or set up."""
    chosen = (env.get("DEVOPS_PROVIDER") or "").strip().lower()
    if chosen:
        return chosen
    if env.get("AZURE_DEVOPS_ORG_URL") and env.get("AZURE_DEVOPS_REPO"):
        return DEVOPS_DEFAULT
    if env.get("GITHUB_TOKEN") and env.get("GITHUB_REPO"):
        return "github"
    return ""


def create_provider(env: Mapping[str, str], hooks: Hooks) -> DevOpsProvider:
    name = provider_name(env)
    if name == "github":
        from devops_github import GitHubProvider
        return GitHubProvider(env, hooks)
    if name == DEVOPS_DEFAULT:
        from devops_azure import AzureDevOpsProvider
        return AzureDevOpsProvider(env, hooks)
    if not name:
        raise ValueError("No source control provider is set up. Choose Azure DevOps or GitHub in Settings.")
    raise ValueError(f"Unknown DEVOPS_PROVIDER {name!r}. Use 'azure_devops' or 'github'.")
