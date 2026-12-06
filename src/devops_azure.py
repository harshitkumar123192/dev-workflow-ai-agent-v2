from __future__ import annotations

import time
from typing import Mapping, Optional
from urllib.parse import quote

import requests
from azure.identity import AzureCliCredential

from agent_core import WorkItem
from devops import DevOpsProvider, Hooks, ToolResult

ADO_RESOURCE_SCOPE = "499b84ac-1321-427f-aa17-267ca6975798/.default"


class AzureDevOpsProvider(DevOpsProvider):
    label = "Azure DevOps"

    def __init__(self, env: Mapping[str, str], hooks: Hooks) -> None:
        super().__init__(env, hooks)
        self._cached_token_value: Optional[str] = None
        self._cached_token_expiry: Optional[float] = None
        self._ado_org_url = env.get("AZURE_DEVOPS_ORG_URL", "").rstrip("/")
        self._ado_project = env.get("AZURE_DEVOPS_PROJECT", "")
        self._ado_repo = env.get("AZURE_DEVOPS_REPO", "")
        self._ado_branch = env.get("AZURE_DEVOPS_DEFAULT_BRANCH", "main") or "main"
        self.default_branch = self._ado_branch
        self.app_folder = env.get("AZURE_DEVOPS_APP_FOLDER", "") or ""
        self.clone_url = f"{self._ado_org_url}/{self._ado_project}/_git/{self._ado_repo}"

    def _ado_headers(self) -> dict:
        """Get an Azure AD bearer token for ADO REST API calls, with caching.
        Reuses the cached token until 5 minutes before expiry."""
        now = time.time()
        if (
            self._cached_token_value
            and self._cached_token_expiry
            and now < self._cached_token_expiry - 300
        ):
            token_value = self._cached_token_value
        else:
            credential = AzureCliCredential(process_timeout=30)
            token = credential.get_token(ADO_RESOURCE_SCOPE)
            self._cached_token_value = token.token
            self._cached_token_expiry = float(token.expires_on)
            token_value = token.token
        return {
            "Authorization": f"Bearer {token_value}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def git_auth_header(self) -> str:
        return self._ado_headers()["Authorization"]

    def after_push(self) -> None:
        # If a PR is already open, reset all reviewer votes to 0 so they must re-vote
        if not self._pr_id:
            return
        try:
            rev_url = (
                f"{self._ado_org_url}/{self._ado_project}"
                f"/_apis/git/repositories/{self._ado_repo}"
                f"/pullrequests/{self._pr_id}/reviewers?api-version=7.1"
            )
            rv = requests.get(rev_url, headers=self._ado_headers(), timeout=10)
            for reviewer in rv.json().get("value", []):
                rid = reviewer.get("id", "")
                if rid and reviewer.get("vote", 0) != 0:
                    put_url = (
                        f"{self._ado_org_url}/{self._ado_project}"
                        f"/_apis/git/repositories/{self._ado_repo}"
                        f"/pullrequests/{self._pr_id}/reviewers/{rid}?api-version=7.1"
                    )
                    r = requests.put(
                        put_url,
                        headers=self._ado_headers(),
                        json={"vote": 0, "id": rid},
                        timeout=10,
                    )
                    self._log(f"vote reset for reviewer {rid}: HTTP {r.status_code}")
        except Exception:
            pass  # non-critical

    def create_pr(self, item: WorkItem, feature_branch: str, test_summary_md: Optional[str]) -> ToolResult:
        """Open a Pull Request in Azure DevOps via REST API."""
        self._feature_branch = feature_branch
        url = (
            f"{self._ado_org_url}/{self._ado_project}"
            f"/_apis/git/repositories/{self._ado_repo}/pullrequests?api-version=7.1"
        )
        body = {
            "title": f"{item.key}: {item.title}",
            "description": (
                f"**Story:** {item.key}\n\n"
                f"**Summary:** {item.description[:500]}\n\n"
                "*This PR was created by DevFlow AI Agent v2.0.*"
            ),
            "sourceRefName": f"refs/heads/{self._feature_branch}",
            "targetRefName": f"refs/heads/{self._ado_branch}",
        }
        resp = requests.post(url, headers=self._ado_headers(), json=body, timeout=15)
        if resp.status_code in (200, 201):
            self._pr_id = resp.json()["pullRequestId"]
            pr_url = (
                f"{self._ado_org_url}/{self._ado_project}"
                f"/_git/{self._ado_repo}/pullrequest/{self._pr_id}"
            )
            self.timeline.append(f"Opened PR #{self._pr_id}: {self._feature_branch} → {self._ado_branch}")
        elif resp.status_code == 409:
            # PR already exists for this branch — find and reuse it
            search_url = (
                f"{self._ado_org_url}/{self._ado_project}"
                f"/_apis/git/repositories/{self._ado_repo}"
                f"/pullrequests?searchCriteria.sourceRefName=refs/heads/{self._feature_branch}"
                f"&searchCriteria.status=active&api-version=7.1"
            )
            sr = requests.get(search_url, headers=self._ado_headers(), timeout=15)
            existing = sr.json().get("value", [])
            if not existing:
                return ToolResult(False, f"Failed to create PR: {resp.status_code} {resp.text[:300]}")
            self._pr_id = existing[0]["pullRequestId"]
            pr_url = (
                f"{self._ado_org_url}/{self._ado_project}"
                f"/_git/{self._ado_repo}/pullrequest/{self._pr_id}"
            )
            self.timeline.append(f"Reusing existing PR #{self._pr_id}: {self._feature_branch} → {self._ado_branch}")
        else:
            return ToolResult(False, f"Failed to create PR: {resp.status_code} {resp.text[:300]}")
        # Post test results as a PR thread comment (common to both new and reused PR)
        if test_summary_md:
            threads_url = (
                f"{self._ado_org_url}/{self._ado_project}"
                f"/_apis/git/repositories/{self._ado_repo}"
                f"/pullrequests/{self._pr_id}/threads?api-version=7.1"
            )
            requests.post(
                threads_url,
                headers=self._ado_headers(),
                json={
                    "comments": [{"parentCommentId": 0, "content": test_summary_md, "commentType": 1}],
                    "status": 1,
                },
                timeout=15,
            )
        self._link("Pull request", pr_url)
        return ToolResult(True, f"PR #{self._pr_id} opened. Review it at: {pr_url}")

    def wait_for_review(self) -> ToolResult:
        """Poll Azure DevOps PR status every 30 seconds until approved or changes requested.
        Returns ok=True when approved, ok=False when changes are requested.
        """
        if not self._pr_id:
            return ToolResult(False, "No PR ID found — create_pr must run first.")

        url = (
            f"{self._ado_org_url}/{self._ado_project}"
            f"/_apis/git/repositories/{self._ado_repo}/pullrequests/{self._pr_id}?api-version=7.1"
        )
        pr_web_url = (
            f"{self._ado_org_url}/{self._ado_project}"
            f"/_git/{self._ado_repo}/pullrequest/{self._pr_id}"
        )
        self._awaiting(
            "pr_review",
            f"Waiting for a reviewer to Approve or Request changes on PR #{self._pr_id}.",
            pr_web_url,
        )
        poll_count = 0
        while True:
            resp = requests.get(url, headers=self._ado_headers(), timeout=15)
            if resp.status_code != 200:
                return ToolResult(False, f"Could not fetch PR status: {resp.status_code}")
            pr = resp.json()
            status = pr.get("status", "")

            # Check reviewer votes
            reviewers = pr.get("reviewers", [])
            votes = [r.get("vote", 0) for r in reviewers]

            if any(v == -10 for v in votes):
                self.timeline.append(f"PR #{self._pr_id} review: changes requested")
                # Fetch latest comment for context
                threads_url = (
                    f"{self._ado_org_url}/{self._ado_project}"
                    f"/_apis/git/repositories/{self._ado_repo}/pullrequests/{self._pr_id}/threads?api-version=7.1"
                )
                tr = requests.get(threads_url, headers=self._ado_headers(), timeout=15)
                comment = "Reviewer requested changes."
                if tr.status_code == 200:
                    threads = [t for t in tr.json().get("value", []) if not t.get("isDeleted")]
                    for thread in reversed(threads):
                        for c in thread.get("comments", []):
                            content = c.get("content", "")
                            # commentType: 3/"system" = ADO system messages; skip those.
                            # ADO returns commentType as int (1=text) or string ("text").
                            ctype = c.get("commentType", "")
                            is_system = ctype in (3, "system")
                            if (
                                not is_system
                                and content
                                and "Agent: DevFlow AI Agent v2.0" not in content
                                and "Automated Test Results" not in content
                            ):
                                comment = content[:300]
                                break
                        else:
                            continue
                        break
                self.last_review_comment = comment
                return ToolResult(False, f"CHANGES_REQUESTED: {comment}")

            if any(v >= 5 for v in votes) or status == "completed":
                self.timeline.append(f"PR #{self._pr_id} review: approved")
                return ToolResult(True, f"APPROVED: PR #{self._pr_id} approved by reviewer.")

            poll_count += 1
            self._log(f"PR status: {status}, votes: {votes}. Checking again in 30s (poll #{poll_count})")
            self._sleep(30)

    def merge_pr(self, item: WorkItem) -> ToolResult:
        """Complete (merge) the PR in Azure DevOps."""
        if not self._pr_id:
            return ToolResult(False, "No PR ID — create_pr must run first.")
        # Get current PR to retrieve lastMergeSourceCommit (required by ADO)
        url = (
            f"{self._ado_org_url}/{self._ado_project}"
            f"/_apis/git/repositories/{self._ado_repo}/pullrequests/{self._pr_id}?api-version=7.1"
        )
        pr = requests.get(url, headers=self._ado_headers(), timeout=15).json()
        last_commit = pr.get("lastMergeSourceCommit", {}).get("commitId", "")
        body = {
            "status": "completed",
            "lastMergeSourceCommit": {"commitId": last_commit},
            "completionOptions": {
                "mergeStrategy": "squash",
                "deleteSourceBranch": False,
            },
        }
        resp = requests.patch(url, headers=self._ado_headers(), json=body, timeout=15)
        if resp.status_code != 200:
            return ToolResult(False, f"Merge failed: {resp.status_code} {resp.text[:300]}")

        # ADO completes the PR asynchronously, so confirm it before anything depends on the merge.
        deadline = time.monotonic() + 120
        while True:
            pr_resp = requests.get(url, headers=self._ado_headers(), timeout=15)
            if not pr_resp.ok:
                return ToolResult(False, f"Could not confirm the merge: HTTP {pr_resp.status_code}")
            pr = pr_resp.json()
            status, merge_status = pr.get("status", ""), pr.get("mergeStatus", "")
            if status == "completed":
                break
            if status == "abandoned":
                return ToolResult(False, f"PR #{self._pr_id} was abandoned instead of merged.")
            if merge_status in ("conflicts", "failure", "rejectedByPolicy"):
                return ToolResult(False, f"PR #{self._pr_id} could not be completed (merge status: {merge_status}). Open it in ADO.")
            if time.monotonic() >= deadline:
                return ToolResult(False, f"PR #{self._pr_id} is still not completed after 2 min (status: {status}, merge status: {merge_status}).")
            self._log(f"Waiting for ADO to complete the merge (status: {status}, merge status: {merge_status})")
            self._sleep(3)

        commit = (pr.get("lastMergeCommit") or {}).get("commitId", "")
        if not commit:
            return ToolResult(False, f"PR #{self._pr_id} is completed but ADO did not report its merge commit.")
        self._merge_commit = commit
        self._merge_branch = (pr.get("targetRefName") or f"refs/heads/{self._ado_branch}").removeprefix("refs/heads/")
        self._link("Merge commit", f"{self._ado_org_url}/{self._ado_project}/_git/{self._ado_repo}/commit/{commit}")
        self.timeline.append(f"PR #{self._pr_id} completed: {self._feature_branch} \u2192 {self._merge_branch} (commit {commit[:7]})")
        return ToolResult(True, f"PR #{self._pr_id} completed into {self._merge_branch}; merge commit {commit[:7]}.")

    def _find_build_for_commit(self, definition_id: int, branch: str, commit: str) -> Optional[dict]:
        resp = requests.get(
            f"{self._ado_org_url}/{self._ado_project}/_apis/build/builds"
            f"?definitions={definition_id}"
            f"&branchName=refs/heads/{quote(branch, safe='/')}"
            f"&queryOrder=queueTimeDescending&$top=25&api-version=7.1",
            headers=self._ado_headers(), timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Could not list pipeline runs: HTTP {resp.status_code}")
        return next(
            (b for b in resp.json().get("value", []) if (b.get("sourceVersion") or "").lower() == commit.lower()),
            None,
        )

    def _diagnose_missing_run(self, definition_id: int, branch: str, commit: str) -> list[str]:
        from pipeline_diag import diagnose_no_trigger
        base = f"{self._ado_org_url}/{self._ado_project}"
        headers = self._ado_headers()
        d = requests.get(f"{base}/_apis/build/definitions/{definition_id}?api-version=7.1", headers=headers, timeout=15)
        d.raise_for_status()
        definition = d.json()

        yaml_text = None
        process = definition.get("process") or {}
        if process.get("type") == 2 and process.get("yamlFilename"):
            repo = (definition.get("repository") or {}).get("id") or self._ado_repo
            y = requests.get(
                f"{base}/_apis/git/repositories/{repo}/items",
                params={
                    "path": "/" + process["yamlFilename"].lstrip("/"),
                    "versionDescriptor.version": commit, "versionDescriptor.versionType": "commit",
                    "includeContent": "true", "api-version": "7.1",
                },
                headers=headers, timeout=15,
            )
            if y.ok:
                yaml_text = y.json().get("content")

        message = ""
        c = requests.get(f"{base}/_apis/git/repositories/{self._ado_repo}/commits/{commit}?api-version=7.1", headers=headers, timeout=15)
        if c.ok:
            message = c.json().get("comment", "")
        return diagnose_no_trigger(definition, yaml_text, branch, message, self._ado_repo)

    def _no_pipeline_triggered(
        self, definition_id: int, name: str, branch: str, commit: str, pipeline_url: str, wait_s: int
    ) -> ToolResult:
        findings: list[str] = []
        try:
            findings = self._diagnose_missing_run(definition_id, branch, commit)
        except Exception as e:  # best effort: the warning itself must still be shown
            self._log(f"Could not inspect the pipeline's trigger settings ({type(e).__name__}).")
        self._link("Pipeline (no run started)", pipeline_url)
        lines = [f"No run of pipeline '{name}' was started for merge commit {commit[:7]} on '{branch}' within {wait_s // 60} min."]
        if findings:
            lines.append("Likely reasons:")
            lines += [f"- {f}" for f in findings]
        else:
            lines.append(
                "Nothing in the pipeline's trigger settings explains it. ADO may be delayed, "
                "or the trigger may be managed elsewhere (for example a branch policy)."
            )
        lines.append("The PR is already merged. Open the pipeline to run it manually, or fix its trigger.")
        self.timeline.append(f"No pipeline run started for merge commit {commit[:7]}")
        return ToolResult(False, "\n".join(lines), warning=True)

    def deploy(self) -> ToolResult:
        """Wait for the pipeline run built from the merge commit, then follow it until the DEV stage
        completes. Gives a warning (not an error) if no run starts or the wait runs out."""
        pipeline_name = self._env.get("AZURE_DEVOPS_PIPELINE_NAME", "")
        if not pipeline_name:
            self.timeline.append("Deployment: no AZURE_DEVOPS_PIPELINE_NAME configured \u2014 skipped")
            return ToolResult(True, "No AZURE_DEVOPS_PIPELINE_NAME set \u2014 skipping deploy.")
        commit = self._merge_commit
        if not commit:
            return ToolResult(False, "No merge commit recorded - merge_pr must complete first.")
        branch = self._merge_branch or self._ado_branch
        wait_s = self._minutes("AZURE_DEVOPS_PIPELINE_WAIT_MINUTES", 3, 1, 30) * 60
        max_s = self._minutes("AZURE_DEVOPS_PIPELINE_TIMEOUT_MINUTES", 120, 5, 720) * 60

        # ── 1. Find pipeline definition ID ──────────────────────────────────
        defs_url = (
            f"{self._ado_org_url}/{self._ado_project}"
            f"/_apis/build/definitions?name={quote(pipeline_name)}&api-version=7.1"
        )
        dr = requests.get(defs_url, headers=self._ado_headers(), timeout=15)
        defs = dr.json().get("value", [])
        if not defs:
            return ToolResult(False, f"Pipeline '{pipeline_name}' not found in ADO project.")
        definition_id = defs[0]["id"]
        pipeline_url = f"{self._ado_org_url}/{self._ado_project}/_build?definitionId={definition_id}"

        # ── 2. Wait for a run built from the merge commit (a stale older run is never accepted) ──
        build = None
        attempt = 0
        deadline = time.monotonic() + wait_s
        while True:
            attempt += 1
            build = self._find_build_for_commit(definition_id, branch, commit)
            if build or time.monotonic() >= deadline:
                break
            self._log(f"No pipeline run for merge commit {commit[:7]} yet (check {attempt}); waiting")
            self._sleep(10)

        if not build:
            return self._no_pipeline_triggered(definition_id, pipeline_name, branch, commit, pipeline_url, wait_s)

        build_id = build["id"]
        build_number = build.get("buildNumber", str(build_id))
        run_url = f"{self._ado_org_url}/{self._ado_project}/_build/results?buildId={build_id}"
        self._log(f"Pipeline run #{build_id} ({build_number}) is building merge commit {commit[:7]}")
        self._link("Pipeline run", run_url)
        self.timeline.append(f"Pipeline run #{build_id} found: {build_number}")

        # ── 3. Follow the run until the DEV stage completes ─────────────────
        timeline_url = (
            f"{self._ado_org_url}/{self._ado_project}"
            f"/_apis/build/builds/{build_id}/timeline?api-version=7.1"
        )
        dev_keywords = {"dev", "deploying to dev", "deploy to dev", "deploy dev"}
        approval_announced = False
        poll_count = 0
        last_active_stage = ""
        give_up_at = time.monotonic() + max_s

        while True:
            if time.monotonic() >= give_up_at:
                self.timeline.append(f"Stopped following pipeline run #{build_id} after {max_s // 60} min")
                return ToolResult(
                    False,
                    f"Stopped waiting after {max_s // 60} min. The run may still be going in ADO: {run_url}",
                    warning=True,
                )
            tr = requests.get(timeline_url, headers=self._ado_headers(), timeout=15)
            if tr.status_code == 204:
                # Build started but timeline not populated yet — wait and retry
                poll_count += 1
                self._log(f"Timeline not ready yet. Poll #{poll_count}, waiting 15s")
                self._sleep(15)
                continue
            if tr.status_code != 200:
                return ToolResult(False, f"Timeline fetch failed: {tr.status_code}")

            records = tr.json().get("records", [])

            # Check overall build result first
            br2 = requests.get(
                f"{self._ado_org_url}/{self._ado_project}/_apis/build/builds/{build_id}?api-version=7.1",
                headers=self._ado_headers(), timeout=15,
            )
            build_info = br2.json()
            overall_result = build_info.get("result", "")
            run_status = build_info.get("status", "")
            if overall_result == "failed":
                return ToolResult(False, f"Pipeline run #{build_id} failed. Check: {run_url}")
            if overall_result == "canceled":
                return ToolResult(False, f"Pipeline run #{build_id} was cancelled in ADO. Run: {run_url}")

            # Separate stage records from job/task records
            stage_records = [r for r in records if r.get("type") == "Stage"]

            # Find the currently-running stage (to show pre-DEV progress)
            active_stage = next(
                (r["name"] for r in stage_records if r.get("state") == "inProgress"),
                None,
            )
            if active_stage and active_stage != last_active_stage:
                last_active_stage = active_stage
                self._log(f"Stage running: '{active_stage}'")

            # Find DEV stage record
            dev_record = next(
                (r for r in stage_records
                 if any(kw in r.get("name", "").lower() for kw in dev_keywords)),
                None,
            )

            if dev_record:
                state = dev_record.get("state", "")
                result = dev_record.get("result", "")
                stage_name = dev_record.get("name", "Deploying to DEV")

                if state == "completed":
                    if result in ("succeeded", "succeededWithIssues"):
                        note = " (with issues)" if result == "succeededWithIssues" else ""
                        self.timeline.append(f"Pipeline run #{build_id}: '{stage_name}' succeeded{note}")
                        return ToolResult(True, f"Deployment to DEV succeeded{note}. Run: {run_url}")
                    if result in ("canceled", "abandoned"):
                        return ToolResult(False, f"'{stage_name}' was cancelled. Run: {run_url}")
                    if result == "skipped":
                        return ToolResult(False, f"'{stage_name}' was skipped. Run: {run_url}")
                    return ToolResult(False, f"'{stage_name}' {result}. Run: {run_url}")

                # Stage appeared and is not yet completed — may be at approval gate
                if not approval_announced:
                    self._log(f"'{stage_name}' stage is {state}.")
                    self._awaiting(
                        "deploy_approval",
                        f"'{stage_name}' may be waiting for an approval gate.",
                        run_url,
                    )
                    approval_announced = True
            elif run_status == "completed":
                # The run is over and never had a DEV stage; polling again would wait forever.
                names = ", ".join(r.get("name", "?") for r in stage_records) or "none"
                return ToolResult(
                    False,
                    f"Pipeline run #{build_id} finished without a DEV stage (stages seen: {names}). Run: {run_url}",
                )

            poll_count += 1
            dev_state = dev_record.get("state", "not started") if dev_record else "not started"
            self._log(f"Poll #{poll_count}: DEV={dev_state}, run={run_status or '?'}. Checking again in 30s")
            self._sleep(30)
