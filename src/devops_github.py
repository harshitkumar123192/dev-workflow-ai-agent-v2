from __future__ import annotations

import base64
import functools
import os
import re
import time
from typing import Mapping, Optional
from urllib.parse import urlsplit

import requests

from agent_core import WorkItem
from devops import DevOpsProvider, Hooks, ToolResult

DEFAULT_API_URL = "https://api.github.com"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TIMEOUT = 15


class GitHubError(RuntimeError):
    """A user-presentable error. Messages never contain the token."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


def web_url_for(api_url: str) -> str:
    """Browser URL that belongs to a REST API URL (github.com, or a GitHub Enterprise Server at <host>/api/v3)."""
    api_url = api_url.rstrip("/")
    if api_url == DEFAULT_API_URL:
        return "https://github.com"
    if api_url.endswith("/api/v3"):
        return api_url[: -len("/api/v3")]
    parts = urlsplit(api_url)
    return f"{parts.scheme}://{parts.netloc}"


class GitHubApi:
    """Minimal GitHub REST client for one repository. The token is only ever sent to the configured API URL."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._token = (env.get("GITHUB_TOKEN") or "").strip()
        self.repo = (env.get("GITHUB_REPO") or "").strip().strip("/")
        self.api_url = ((env.get("GITHUB_API_URL") or "").strip() or DEFAULT_API_URL).rstrip("/")
        if not (self._token and self.repo):
            raise GitHubError("GitHub is not configured. Set the access token and repository (owner/name) in Settings.", 400)
        if not REPO_RE.match(self.repo):
            raise GitHubError("The GitHub repository must look like owner/name.", 400)
        if not self.api_url.startswith("https://"):
            raise GitHubError("The GitHub API URL must start with https://", 400)
        self.web_url = web_url_for(self.api_url)
        self.owner = self.repo.split("/", 1)[0]

    @property
    def clone_url(self) -> str:
        return f"{self.web_url}/{self.repo}.git"

    def git_auth_header(self) -> str:
        # git over HTTPS accepts the token as the password of a Basic credential
        raw = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
        return f"Basic {raw}"

    def request(self, method: str, path: str, *, params: Optional[dict] = None, json: Optional[dict] = None) -> requests.Response:
        try:
            return requests.request(
                method, f"{self.api_url}{path}", params=params, json=json, timeout=_TIMEOUT,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        except requests.RequestException as e:
            raise GitHubError(f"Could not reach GitHub ({type(e).__name__}).") from None

    @staticmethod
    def detail(resp: requests.Response) -> str:
        try:
            return str(resp.json().get("message", ""))[:200]
        except ValueError:
            return ""

    def fail(self, resp: requests.Response, what: str) -> GitHubError:
        detail = self.detail(resp)
        suffix = f" {detail}" if detail else ""
        if resp.status_code == 401:
            return GitHubError("GitHub authentication failed (401). Check the access token.", 401)
        if resp.status_code == 403:
            return GitHubError(f"GitHub denied access (403) while {what}.{suffix}", 403)
        if resp.status_code == 404:
            return GitHubError(f"Not found while {what}. Check the repository name and that the token can see it.", 404)
        return GitHubError(f"GitHub returned HTTP {resp.status_code} while {what}.{suffix}")

    def get_json(self, path: str, what: str, params: Optional[dict] = None):
        resp = self.request("GET", path, params=params)
        if not resp.ok:
            raise self.fail(resp, what)
        return resp.json()

    def get_pages(self, path: str, what: str, key: Optional[str] = None, max_pages: int = 5) -> list:
        items: list = []
        for page in range(1, max_pages + 1):
            data = self.get_json(path, what, {"per_page": 100, "page": page})
            batch = data.get(key, []) if key else data
            items += batch
            if len(batch) < 100:
                break
        return items


def find_workflow(api: GitHubApi, wanted: str) -> Optional[dict]:
    wanted = wanted.strip().lower()
    for wf in api.get_pages(f"/repos/{api.repo}/actions/workflows", "listing workflows", key="workflows"):
        if wanted in (str(wf["id"]), wf.get("name", "").lower(), os.path.basename(wf.get("path", "")).lower()):
            return wf
    return None


def _guarded(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except GitHubError as e:
            return ToolResult(False, str(e))
    return wrapper


class GitHubProvider(DevOpsProvider):
    label = "GitHub"

    def __init__(self, env: Mapping[str, str], hooks: Hooks) -> None:
        super().__init__(env, hooks)
        self._api = GitHubApi(env)
        self._repo = self._api.repo
        self.default_branch = env.get("GITHUB_DEFAULT_BRANCH", "") or "main"
        self.app_folder = env.get("GITHUB_APP_FOLDER", "") or ""
        self.clone_url = self._api.clone_url
        self._pr_url = ""

    def git_auth_header(self) -> str:
        return self._api.git_auth_header()

    @_guarded
    def create_pr(self, item: WorkItem, feature_branch: str, test_summary_md: Optional[str]) -> ToolResult:
        self._feature_branch = feature_branch
        resp = self._api.request("POST", f"/repos/{self._repo}/pulls", json={
            "title": f"{item.key}: {item.title}",
            "head": feature_branch,
            "base": self.default_branch,
            "body": (
                f"**Story:** {item.key}\n\n"
                f"**Summary:** {item.description[:500]}\n\n"
                "*This PR was created by DevFlow AI Agent v2.0.*"
            ),
        })
        if resp.status_code == 201:
            pr = resp.json()
            self.timeline.append(f"Opened PR #{pr['number']}: {feature_branch} → {self.default_branch}")
        elif resp.status_code == 422:
            # Most often a PR for this branch already exists: find and reuse it
            existing = self._api.get_json(
                f"/repos/{self._repo}/pulls", "looking for an existing pull request",
                {"head": f"{self._api.owner}:{feature_branch}", "state": "open"},
            )
            if not existing:
                return ToolResult(False, f"Failed to create PR: 422 {self._api.detail(resp)}")
            pr = existing[0]
            self.timeline.append(f"Reusing existing PR #{pr['number']}: {feature_branch} → {self.default_branch}")
        else:
            raise self._api.fail(resp, "creating the pull request")
        self._pr_id = pr["number"]
        self._pr_url = pr["html_url"]
        if test_summary_md:
            self._api.request("POST", f"/repos/{self._repo}/issues/{self._pr_id}/comments", json={"body": test_summary_md})
        self._link("Pull request", self._pr_url)
        return ToolResult(True, f"PR #{self._pr_id} opened. Review it at: {self._pr_url}")

    def _review_comment(self, review: dict) -> str:
        parts = []
        if (review.get("body") or "").strip():
            parts.append(review["body"].strip())
        try:
            inline = self._api.get_json(
                f"/repos/{self._repo}/pulls/{self._pr_id}/reviews/{review['id']}/comments",
                "reading review comments", {"per_page": 30},
            )
        except GitHubError:
            inline = []  # the review body alone is still useful
        for c in inline:
            line = c.get("line") or c.get("original_line") or ""
            parts.append(f"{c.get('path', '')}:{line}: {c.get('body', '')}")
        return "\n".join(parts)[:500] or "Reviewer requested changes."

    @_guarded
    def wait_for_review(self) -> ToolResult:
        """Poll the PR every 30 seconds until approved or changes requested.
        Only reviews of the current head commit count, so a review from before the last push is ignored."""
        if not self._pr_id:
            return ToolResult(False, "No PR ID found — create_pr must run first.")
        self._awaiting(
            "pr_review",
            f"Waiting for a reviewer to Approve or Request changes on PR #{self._pr_id}.",
            self._pr_url,
        )
        base = f"/repos/{self._repo}/pulls/{self._pr_id}"
        poll_count = 0
        while True:
            pr = self._api.get_json(base, "fetching the pull request")
            if pr.get("merged"):
                self.timeline.append(f"PR #{self._pr_id} review: approved")
                return ToolResult(True, f"APPROVED: PR #{self._pr_id} was already merged.")
            if pr.get("state") == "closed":
                return ToolResult(False, f"PR #{self._pr_id} was closed without merging.")

            head = pr["head"]["sha"]
            latest: dict[str, dict] = {}
            for r in self._api.get_pages(f"{base}/reviews", "reading reviews"):
                if r.get("commit_id") != head or r.get("state") in ("COMMENTED", "PENDING"):
                    continue
                latest[(r.get("user") or {}).get("login", "")] = r  # a later review by the same person replaces the earlier one
            active = [r for r in latest.values() if r.get("state") in ("APPROVED", "CHANGES_REQUESTED")]

            changes = [r for r in active if r["state"] == "CHANGES_REQUESTED"]
            if changes:
                self.timeline.append(f"PR #{self._pr_id} review: changes requested")
                comment = self._review_comment(changes[-1])
                self.last_review_comment = comment
                return ToolResult(False, f"CHANGES_REQUESTED: {comment}")
            if active:
                self.timeline.append(f"PR #{self._pr_id} review: approved")
                return ToolResult(True, f"APPROVED: PR #{self._pr_id} approved by reviewer.")

            poll_count += 1
            self._log(f"PR state: {pr.get('state')}, no review of the latest commit yet. Checking again in 30s (poll #{poll_count})")
            self._sleep(30)

    @_guarded
    def merge_pr(self, item: WorkItem) -> ToolResult:
        if not self._pr_id:
            return ToolResult(False, "No PR ID — create_pr must run first.")
        base = f"/repos/{self._repo}/pulls/{self._pr_id}"
        pr = self._api.get_json(base, "fetching the pull request")
        resp = self._api.request("PUT", f"{base}/merge", json={"merge_method": "squash", "sha": pr["head"]["sha"]})
        if resp.status_code == 405:
            return ToolResult(False, f"PR #{self._pr_id} cannot be merged: {self._api.detail(resp)} Open it in GitHub.")
        if resp.status_code == 409:
            return ToolResult(False, f"PR #{self._pr_id} changed while merging: {self._api.detail(resp)}")
        if not resp.ok:
            raise self._api.fail(resp, "merging the pull request")

        commit = resp.json().get("sha", "")
        if not commit:
            return ToolResult(False, f"PR #{self._pr_id} was merged but GitHub did not report the merge commit.")
        self._merge_commit = commit
        self._merge_branch = (pr.get("base") or {}).get("ref") or self.default_branch
        self._link("Merge commit", f"{self._api.web_url}/{self._repo}/commit/{commit}")
        self.timeline.append(f"PR #{self._pr_id} merged: {self._feature_branch} \u2192 {self._merge_branch} (commit {commit[:7]})")
        return ToolResult(True, f"PR #{self._pr_id} merged into {self._merge_branch}; merge commit {commit[:7]}.")

    def _find_run_for_commit(self, workflow_id: int, commit: str) -> Optional[dict]:
        data = self._api.get_json(
            f"/repos/{self._repo}/actions/workflows/{workflow_id}/runs", "listing workflow runs",
            {"head_sha": commit, "per_page": 5},
        )
        return next((r for r in data.get("workflow_runs", []) if (r.get("head_sha") or "").lower() == commit.lower()), None)

    def _diagnose_missing_run(self, workflow: dict, branch: str, commit: str) -> list[str]:
        from pipeline_diag import diagnose_no_workflow_run
        yaml_text = None
        r = self._api.request("GET", f"/repos/{self._repo}/contents/{workflow.get('path', '')}", params={"ref": commit})
        if r.ok and r.json().get("encoding") == "base64":
            yaml_text = base64.b64decode(r.json().get("content", "")).decode("utf-8", errors="replace")
        message = ""
        c = self._api.request("GET", f"/repos/{self._repo}/commits/{commit}")
        if c.ok:
            message = (c.json().get("commit") or {}).get("message", "")
        return diagnose_no_workflow_run(workflow, yaml_text, branch, message)

    def _no_run_triggered(self, workflow: dict, branch: str, commit: str, workflow_url: str, wait_s: int) -> ToolResult:
        findings: list[str] = []
        try:
            findings = self._diagnose_missing_run(workflow, branch, commit)
        except Exception as e:  # best effort: the warning itself must still be shown
            self._log(f"Could not inspect the workflow's trigger settings ({type(e).__name__}).")
        self._link("Workflow (no run started)", workflow_url)
        name = workflow.get("name", "workflow")
        lines = [f"No run of workflow '{name}' was started for merge commit {commit[:7]} on '{branch}' within {wait_s // 60} min."]
        if findings:
            lines.append("Likely reasons:")
            lines += [f"- {f}" for f in findings]
        else:
            lines.append("Nothing in the workflow's trigger settings explains it. GitHub may be delayed, or Actions may be disabled for the repository.")
        lines.append("The PR is already merged. Open the workflow to run it manually, or fix its trigger.")
        self.timeline.append(f"No workflow run started for merge commit {commit[:7]}")
        return ToolResult(False, "\n".join(lines), warning=True)

    @staticmethod
    def _outcome(conclusion: str, what: str, run_url: str) -> ToolResult:
        if conclusion in ("success", "neutral"):
            return ToolResult(True, f"{what} succeeded. Run: {run_url}")
        if conclusion in ("cancelled", "skipped"):
            return ToolResult(False, f"{what} was {conclusion}. Run: {run_url}")
        return ToolResult(False, f"{what} {conclusion or 'did not succeed'}. Run: {run_url}")

    @_guarded
    def deploy(self) -> ToolResult:
        """Wait for the workflow run built from the merge commit and follow it until it (or the configured
        deploy job) completes. Gives a warning (not an error) if no run starts or the wait runs out."""
        wanted = self._env.get("GITHUB_WORKFLOW", "").strip()
        if not wanted:
            self.timeline.append("Deployment: no GITHUB_WORKFLOW configured \u2014 skipped")
            return ToolResult(True, "No GITHUB_WORKFLOW set \u2014 skipping deploy.")
        commit = self._merge_commit
        if not commit:
            return ToolResult(False, "No merge commit recorded - merge_pr must complete first.")
        branch = self._merge_branch or self.default_branch
        wait_s = self._minutes("GITHUB_WORKFLOW_WAIT_MINUTES", 3, 1, 30) * 60
        max_s = self._minutes("GITHUB_WORKFLOW_TIMEOUT_MINUTES", 120, 5, 720) * 60
        job_filter = self._env.get("GITHUB_DEPLOY_JOB", "").strip().lower()

        workflow = find_workflow(self._api, wanted)
        if not workflow:
            return ToolResult(False, f"Workflow '{wanted}' not found in {self._repo}.")
        workflow_url = f"{self._api.web_url}/{self._repo}/actions/workflows/{os.path.basename(workflow.get('path', ''))}"

        # A stale older run is never accepted: the run must be built from the merge commit.
        run = None
        attempt = 0
        deadline = time.monotonic() + wait_s
        while True:
            attempt += 1
            run = self._find_run_for_commit(workflow["id"], commit)
            if run or time.monotonic() >= deadline:
                break
            self._log(f"No workflow run for merge commit {commit[:7]} yet (check {attempt}); waiting")
            self._sleep(10)
        if not run:
            return self._no_run_triggered(workflow, branch, commit, workflow_url, wait_s)

        run_id = run["id"]
        run_url = run["html_url"]
        run_no = run.get("run_number", run_id)
        self._log(f"Workflow run #{run_no} is building merge commit {commit[:7]}")
        self._link("Workflow run", run_url)
        self.timeline.append(f"Workflow run #{run_no} found")

        approval_announced = False
        last_active = ""
        poll_count = 0
        give_up_at = time.monotonic() + max_s
        while True:
            if time.monotonic() >= give_up_at:
                self.timeline.append(f"Stopped following workflow run #{run_no} after {max_s // 60} min")
                return ToolResult(
                    False,
                    f"Stopped waiting after {max_s // 60} min. The run may still be going in GitHub: {run_url}",
                    warning=True,
                )
            info = self._api.get_json(f"/repos/{self._repo}/actions/runs/{run_id}", "fetching the workflow run")
            status, conclusion = info.get("status", ""), info.get("conclusion") or ""
            jobs = self._api.get_json(
                f"/repos/{self._repo}/actions/runs/{run_id}/jobs", "fetching the workflow jobs", {"per_page": 100}
            ).get("jobs", [])

            active = next((j["name"] for j in jobs if j.get("status") == "in_progress"), "")
            if active and active != last_active:
                last_active = active
                self._log(f"Job running: '{active}'")

            target = next((j for j in jobs if job_filter and job_filter in j.get("name", "").lower()), None)
            waiting = status == "waiting" or (target is not None and target.get("status") == "waiting")
            if waiting and not approval_announced:
                self._awaiting("deploy_approval", "The deployment is waiting for an environment approval.", run_url)
                approval_announced = True

            if job_filter:
                if target and target.get("status") == "completed":
                    what = f"Job '{target['name']}'"
                    result = self._outcome(target.get("conclusion") or "", what, run_url)
                    if result.ok:
                        self.timeline.append(f"Workflow run #{run_no}: '{target['name']}' succeeded")
                    return result
                if not target and status == "completed":
                    names = ", ".join(j.get("name", "?") for j in jobs) or "none"
                    return ToolResult(False, f"Workflow run #{run_id} finished without a job matching '{job_filter}' (jobs seen: {names}). Run: {run_url}")
            elif status == "completed":
                result = self._outcome(conclusion, f"Workflow run #{run_id}", run_url)
                if result.ok:
                    self.timeline.append(f"Workflow run #{run_no} succeeded")
                return result

            poll_count += 1
            self._log(f"Poll #{poll_count}: run={status or '?'}. Checking again in 30s")
            self._sleep(30)
