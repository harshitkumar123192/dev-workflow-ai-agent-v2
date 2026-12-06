from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Mapping, Optional
from urllib.parse import quote

import requests

from devops import provider_name
from llm_client import LLMClient
from settings_store import SELECT_OPTIONS, missing_required, section_provider

_TIMEOUT = 15
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
PAGE_SIZE = 50
_TEXT_SPECIAL = re.compile(r'[+\-&|!(){}\[\]^~*?\\:"]')
_PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")
MAX_SEARCH_WORDS = 8


def title_jql(query: str) -> str:
    """JQL that matches every word of the search text as the start of a word in the title. Empty means no filter."""
    words = _TEXT_SPECIAL.sub(" ", query).split()[:MAX_SEARCH_WORDS]  # drops characters with special meaning in JQL
    return " AND ".join(f'summary ~ "{w}*"' for w in words)


class IntegrationError(Exception):
    """A user-presentable error. Messages never contain credentials."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


class JiraClient:
    def __init__(self, env: Mapping[str, str]) -> None:
        self.base = (env.get("JIRA_BASE_URL") or "").rstrip("/")
        self._auth = (env.get("JIRA_USER_EMAIL") or "", env.get("JIRA_API_TOKEN") or "")
        if not (self.base and self._auth[0] and self._auth[1]):
            raise IntegrationError("Jira is not configured. Set the URL, email and API token in Settings.", 400)

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        try:
            resp = requests.get(
                f"{self.base}{path}", params=params, auth=self._auth,
                headers={"Accept": "application/json"}, timeout=_TIMEOUT,
            )
        except requests.RequestException as e:
            raise IntegrationError(f"Could not reach Jira ({type(e).__name__}).") from None
        if resp.status_code == 401:
            raise IntegrationError("Jira authentication failed (401). Check the email and API token.", 401)
        if resp.status_code == 403:
            raise IntegrationError("Jira denied access (403) for this account.", 403)
        if resp.status_code == 404:
            raise IntegrationError("Not found in Jira, or this account cannot see it.", 404)
        if not resp.ok:
            raise IntegrationError(f"Jira returned HTTP {resp.status_code}.")
        return resp.json()

    def myself(self) -> str:
        return self._get("/rest/api/3/myself").get("displayName", "")

    def story(self, key: str) -> dict:
        data = self._get(f"/rest/api/3/issue/{key}", {"fields": "summary,status,issuetype,assignee"})
        return self._issue(data)

    def boards(self, start_at: int = 0, name: str = "") -> dict:
        def page(params: dict) -> dict:
            data = self._get("/rest/agile/1.0/board", {"startAt": start_at, "maxResults": PAGE_SIZE, **params})
            return {
                "boards": [
                    {
                        "id": b["id"], "name": b.get("name", ""), "type": b.get("type", ""),
                        "project": (b.get("location") or {}).get("projectKey", ""),
                    }
                    for b in data.get("values", [])
                ],
                "next": None if data.get("isLast", True) else start_at + PAGE_SIZE,
            }

        result = page({"name": name} if name else {})
        if name and _PROJECT_KEY_RE.match(name.upper()):
            # Also match boards by project key (HDSC finds the boards of project HDSC)
            try:
                by_project = page({"projectKeyOrId": name.upper()})
            except IntegrationError:
                by_project = {"boards": [], "next": None}  # not a project this account can see
            seen = {b["id"] for b in result["boards"]}
            result["boards"] += [b for b in by_project["boards"] if b["id"] not in seen]
            if by_project["next"] is not None and result["next"] is None:
                result["next"] = by_project["next"]
        return result

    def _project_keys(self, board_id: int) -> list[str]:
        data = self._get(f"/rest/agile/1.0/board/{board_id}/project")
        return [p["key"] for p in data.get("values", []) if _PROJECT_KEY_RE.match(p.get("key", ""))][:20]

    def _board_page(self, board_id: int, start_at: int, jql: str) -> dict:
        params: dict = {"startAt": start_at, "maxResults": PAGE_SIZE, "fields": "summary,status,issuetype,assignee"}
        if jql:
            params["jql"] = jql
        data = self._get(f"/rest/agile/1.0/board/{board_id}/issue", params)
        total = data.get("total", 0)
        return {
            "issues": [self._issue(i) for i in data.get("issues", [])],
            "next": start_at + PAGE_SIZE if start_at + PAGE_SIZE < total else None,
        }

    def board_issues(self, board_id: int, start_at: int = 0, query: str = "") -> dict:
        """Stories on a board whose title matches the search text, with an issue whose key matches listed first."""
        q = query.strip()
        page = self._board_page(board_id, start_at, title_jql(q))
        if start_at or not q:
            return page
        key_jql = ""
        if ISSUE_KEY_RE.match(q.upper()):
            key_jql = f'key = "{q.upper()}"'
        elif q.isdigit() and len(q) <= 9:
            # A bare number is an issue number in one of the board's projects: 5928 -> HDSC-5928
            keys = ", ".join(f'"{p}-{int(q)}"' for p in self._project_keys(board_id))
            key_jql = f"key in ({keys})" if keys else ""
        if key_jql:
            by_key = self._board_page(board_id, 0, key_jql)["issues"]
            seen = {i["key"] for i in by_key}
            page["issues"] = by_key + [i for i in page["issues"] if i["key"] not in seen]
        return page

    def _issue(self, data: dict) -> dict:
        f = data.get("fields", {})
        return {
            "key": data.get("key", ""),
            "summary": f.get("summary", ""),
            "status": (f.get("status") or {}).get("name", ""),
            "type": (f.get("issuetype") or {}).get("name", ""),
            "assignee": (f.get("assignee") or {}).get("displayName", ""),
            "url": f"{self.base}/browse/{data.get('key', '')}",
        }


_AZ_MISSING = (
    "Azure CLI not found. Install it, then restart the server. "
    "macOS: brew install azure-cli | Windows: winget install Microsoft.AzureCLI"
)

_az_lock = threading.Lock()
_az_cache: Optional[tuple] = None  # (monotonic time, status)
_login: dict = {"proc": None, "lines": []}


def _kill_login(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        # az is a .cmd wrapper on Windows; kill the whole tree or the sign-in keeps waiting in the background
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        proc.kill()


def _read_azure_status() -> dict:
    az = shutil.which("az")
    if not az:
        return {"installed": False, "signed_in": False, "user": "", "hint": _AZ_MISSING}
    try:
        p = subprocess.run(
            [az, "account", "show", "--query", "user.name", "-o", "tsv"],
            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {"installed": True, "signed_in": False, "user": "", "hint": "The Azure CLI did not respond."}
    user = p.stdout.strip() if p.returncode == 0 else ""
    return {"installed": True, "signed_in": bool(user), "user": user, "hint": "" if user else "Not signed in to Azure."}


def azure_status(max_age: float = 0) -> dict:
    """Azure CLI installed / signed in. A cached answer younger than max_age seconds may be returned."""
    global _az_cache
    with _az_lock:
        cached = _az_cache
    if cached and max_age and time.monotonic() - cached[0] < max_age:
        status = cached[1]
    else:
        status = _read_azure_status()
        with _az_lock:
            _az_cache = (time.monotonic(), status)
    proc = _login["proc"]
    return {
        **status,
        "login_running": bool(proc and proc.poll() is None),
        "login_hint": _login["lines"][-1] if _login["lines"] else "",
    }


def azure_login_start() -> dict:
    """Run 'az login' on this machine (opens the browser). Fixed command, no user input."""
    az = shutil.which("az")
    if not az:
        raise IntegrationError(_AZ_MISSING, 400)
    with _az_lock:
        running = _login["proc"]
        if running and running.poll() is None:
            return {"started": False}
        proc = subprocess.Popen(
            [az, "login"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        _login.update(proc=proc, lines=[])

    def pump() -> None:
        # Only the device-code line is kept; the rest of the output lists accounts and is dropped.
        for line in proc.stdout:
            if "devicelogin" in line.lower():
                _login["lines"].append(line.strip()[:300])

    threading.Thread(target=pump, daemon=True).start()
    stopper = threading.Timer(300, lambda: _kill_login(proc))  # never wait on a login forever
    stopper.daemon = True
    stopper.start()
    return {"started": True}


def azure_login_cancel() -> dict:
    """Stop a sign-in that is still waiting (for example the browser window was closed) so it can be restarted."""
    with _az_lock:
        proc = _login["proc"]
        _login["lines"] = []
    if proc:
        _kill_login(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    return {"cancelled": True}


def _still_needed(missing: list, provider_label: str = "") -> str:
    where = f" for {provider_label}" if provider_label else ""
    return f"Still needed{where}: " + ", ".join(f.label for f in missing) + "."


def setup_items(env: Mapping[str, str]) -> list[dict]:
    """Per-section setup state from the same required-field rules Settings enforces on save. No network calls."""
    llm_labels = dict(SELECT_OPTIONS["LLM_PROVIDER"])
    llm_provider = section_provider("llm", env)
    llm_missing = missing_required("llm", env)
    if llm_missing and any(f.kind == "select" for f in llm_missing):
        llm_hint = "Auto-detect found no credentials. Choose a provider and add its details."
    elif llm_missing:
        llm_hint = _still_needed(llm_missing, llm_labels.get(llm_provider, ""))
    elif llm_provider == "none":
        llm_hint = "No language model selected. Choose a provider and add its details."
    else:
        llm_hint = ""
    items = [{"id": "llm", "label": "Language model", "ok": not llm_hint, "hint": llm_hint}]

    jira_missing = missing_required("jira", env)
    items.append({
        "id": "jira", "label": "Jira", "ok": not jira_missing,
        "hint": _still_needed(jira_missing) if jira_missing else "",
    })

    devops_labels = dict(SELECT_OPTIONS["DEVOPS_PROVIDER"])
    devops_provider = section_provider("devops", env)
    devops_missing = missing_required("devops", env)
    if not devops_provider:
        items.append({
            "id": "devops", "label": "Source control and pipeline", "ok": False,
            "hint": "Choose Azure DevOps or GitHub, then add its details.",
        })
    else:
        items.append({
            "id": "devops", "label": devops_labels.get(devops_provider, devops_provider), "ok": not devops_missing,
            "hint": _still_needed(devops_missing) if devops_missing else "",
        })
    return items


def readiness(env: Mapping[str, str]) -> list[dict]:
    """What a fresh install still needs: required settings, a working language model, and the Azure sign-in when used."""
    items = setup_items(env)
    llm = items[0]
    if llm["ok"]:
        try:
            if not LLMClient(env, quiet=True).available:
                llm.update(ok=False, hint="Choose a language model provider and add its details.")
        except Exception as e:
            llm.update(ok=False, hint=str(e)[:200])

    if section_provider("devops", env) == "azure_devops":
        az = azure_status(max_age=15)
        az_hint = _AZ_MISSING if not az["installed"] else "Use 'Sign in to Azure' under Source control and pipeline in Settings (or run 'az login')."
        items.append({"id": "azure", "label": "Azure sign-in", "ok": az["signed_in"], "hint": "" if az["signed_in"] else az_hint})
    return items


def check_jira(env: Mapping[str, str]) -> str:
    return f"Signed in as {JiraClient(env).myself()}"


def check_llm(env: Mapping[str, str]) -> str:
    try:
        llm = LLMClient(env, quiet=True)
        if not llm.available:
            return "LLM is switched off (demo sequence). Choose a provider to use a model."
        reply = llm.complete("Reply with exactly: OK", max_tokens=300)
    except Exception as e:
        # Provider SDK errors can echo request details, so only expose the type and a short message.
        raise IntegrationError(f"{type(e).__name__}: {str(e)[:300]}") from None
    return f"{llm.provider} / {llm.model} replied: {reply[:60]!r}"


def _ado_get(url: str, headers: dict) -> dict:
    try:
        resp = requests.get(url, headers=headers, timeout=_TIMEOUT)
    except requests.RequestException as e:
        raise IntegrationError(f"Could not reach Azure DevOps ({type(e).__name__}).") from None
    if resp.status_code in (401, 403):
        raise IntegrationError(f"Azure DevOps denied access ({resp.status_code}).", resp.status_code)
    if resp.status_code == 404:
        raise IntegrationError("Not found. Check the organization, project and repository names.", 404)
    if not resp.ok:
        raise IntegrationError(f"Azure DevOps returned HTTP {resp.status_code}.")
    return resp.json()


def check_ado(env: Mapping[str, str]) -> str:
    from azure.identity import AzureCliCredential

    org = (env.get("AZURE_DEVOPS_ORG_URL") or "").rstrip("/")
    project = env.get("AZURE_DEVOPS_PROJECT") or ""
    repo = env.get("AZURE_DEVOPS_REPO") or ""
    if not (org and project and repo):
        raise IntegrationError("Azure DevOps organization URL, project and repository are required.", 400)
    try:
        token = AzureCliCredential(process_timeout=30).get_token("499b84ac-1321-427f-aa17-267ca6975798/.default").token
    except Exception:
        raise IntegrationError(
            "Not signed in to Azure. Click 'Sign in to Azure' above (or run 'az login' in a terminal), then test again.", 401
        ) from None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    base = f"{org}/{project}/_apis"

    repo_info = _ado_get(f"{base}/git/repositories/{repo}?api-version=7.1", headers)
    parts = [f"repository '{repo_info.get('name', repo)}' reachable"]

    branch = env.get("AZURE_DEVOPS_DEFAULT_BRANCH") or "main"
    refs = _ado_get(f"{base}/git/repositories/{repo}/refs?filter=heads/{quote(branch, safe='/')}&api-version=7.1", headers)
    if not any(r.get("name") == f"refs/heads/{branch}" for r in refs.get("value", [])):
        raise IntegrationError(f"The repository is reachable, but branch '{branch}' does not exist in it.", 404)
    parts.append(f"branch '{branch}' found")

    pipeline = env.get("AZURE_DEVOPS_PIPELINE_NAME") or ""
    if pipeline:
        defs = _ado_get(f"{base}/build/definitions?name={quote(pipeline)}&api-version=7.1", headers)
        if not defs.get("value"):
            raise IntegrationError(f"The repository is reachable, but pipeline '{pipeline}' was not found in the project.", 404)
        parts.append(f"pipeline '{pipeline}' found")

    if not shutil.which("git"):
        raise IntegrationError("Azure DevOps is reachable, but git is not installed or not on the PATH.", 400)
    parts.append("git installed")
    message = "; ".join(parts)
    return message[0].upper() + message[1:]


def check_github(env: Mapping[str, str]) -> str:
    from devops_github import GitHubApi, GitHubError, find_workflow

    try:
        api = GitHubApi(env)
        user = api.get_json("/user", "checking the token")
        repo = api.get_json(f"/repos/{api.repo}", "reading the repository")
        parts = [f"signed in as {user.get('login', '?')}", f"repository '{repo.get('full_name', api.repo)}' reachable"]
        perms = repo.get("permissions")
        if perms is not None and not perms.get("push"):
            raise IntegrationError("The token can read the repository but cannot push to it.", 403)

        branch = env.get("GITHUB_DEFAULT_BRANCH") or "main"
        if api.request("GET", f"/repos/{api.repo}/branches/{quote(branch, safe='/')}").status_code == 404:
            raise IntegrationError(f"The repository is reachable, but branch '{branch}' does not exist in it.", 404)
        parts.append(f"branch '{branch}' found")

        workflow = (env.get("GITHUB_WORKFLOW") or "").strip()
        if workflow:
            if not find_workflow(api, workflow):
                raise IntegrationError(f"The repository is reachable, but workflow '{workflow}' was not found in it.", 404)
            parts.append(f"workflow '{workflow}' found")
    except GitHubError as e:
        raise IntegrationError(str(e), e.status) from None

    if not shutil.which("git"):
        raise IntegrationError("GitHub is reachable, but git is not installed or not on the PATH.", 400)
    parts.append("git installed")
    message = "; ".join(parts)
    return message[0].upper() + message[1:]


def check_devops(env: Mapping[str, str]) -> str:
    provider = provider_name(env)
    if provider == "github":
        return check_github(env)
    if provider == "azure_devops":
        return check_ado(env)
    raise IntegrationError("Choose Azure DevOps or GitHub first.", 400)
