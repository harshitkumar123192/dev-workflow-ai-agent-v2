from __future__ import annotations

import fnmatch
import re
from typing import Optional

import yaml

_SKIP_CI = re.compile(
    r"\[(skip ci|ci skip|no ci|skip azurepipelines|azurepipelines skip|skip azpipelines|azpipelines skip|skip azdevops|azdevops skip)\]"
    r"|\*\*\*NO_CI\*\*\*",
    re.IGNORECASE,
)
_SKIP_ACTIONS = re.compile(r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]|skip-checks:\s*true", re.IGNORECASE)
YAML_PROCESS_TYPE = 2


def _short(ref: str) -> str:
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def branch_matches(branch: str, include: list[str], exclude: list[str]) -> bool:
    """ADO branch-filter semantics: no include list means every branch; excludes always win."""
    b = _short(branch)
    included = not include or any(fnmatch.fnmatchcase(b, _short(str(p))) for p in include)
    return included and not any(fnmatch.fnmatchcase(b, _short(str(p))) for p in exclude)


def _classic_findings(ci: Optional[dict], branch: str) -> list[str]:
    if ci is None:
        return ["The pipeline has no continuous-integration trigger configured."]
    filters = ci.get("branchFilters") or []
    include = [f[1:] for f in filters if f.startswith("+")]
    exclude = [f[1:] for f in filters if f.startswith("-")]
    if not branch_matches(branch, include, exclude):
        return [f"The pipeline's CI trigger branch filters ({', '.join(filters)}) do not include '{branch}'."]
    return []


def _yaml_findings(yaml_text: Optional[str], branch: str) -> list[str]:
    if yaml_text is None:
        return ["The pipeline's YAML file could not be read, so its trigger section was not checked."]
    try:
        cfg = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return ["The pipeline's YAML file could not be parsed, so its trigger section was not checked."]
    if not isinstance(cfg, dict) or "trigger" not in cfg:
        return []  # no trigger section means CI runs for every branch

    trig = cfg["trigger"]
    if isinstance(trig, str) and trig.strip().lower() == "none":
        return ["The pipeline YAML sets 'trigger: none', so a merge never starts it."]

    include: list = []
    exclude: list = []
    findings: list[str] = []
    if isinstance(trig, list):
        include = trig
    elif isinstance(trig, dict):
        branches = trig.get("branches")
        if isinstance(branches, list):
            include = branches
        elif isinstance(branches, dict):
            include = branches.get("include") or []
            exclude = branches.get("exclude") or []
        if trig.get("paths"):
            findings.append("The YAML trigger has path filters: a merge only starts the pipeline if it changes matching files.")
    if not branch_matches(branch, include, exclude):
        findings.insert(0, f"The pipeline YAML trigger does not cover branch '{branch}' (include: {include or 'all'}, exclude: {exclude or 'none'}).")
    return findings


def diagnose_no_trigger(
    definition: dict,
    yaml_text: Optional[str],
    branch: str,
    commit_message: str,
    repo_name: str,
) -> list[str]:
    """Plain-language reasons a merge into `branch` did not start the pipeline. Empty if none is found."""
    findings: list[str] = []

    queue_status = (definition.get("queueStatus") or "enabled").lower()
    if queue_status != "enabled":
        findings.append(f"The pipeline is {queue_status}; disabled or paused pipelines do not start runs.")

    built_repo = (definition.get("repository") or {}).get("name") or ""
    if built_repo and repo_name and built_repo.lower() != repo_name.lower():
        findings.append(f"The pipeline builds repository '{built_repo}', not '{repo_name}', so merges here do not trigger it.")

    if _SKIP_CI.search(commit_message or ""):
        findings.append("The merge commit message contains a skip-CI marker such as [skip ci].")

    ci = next((t for t in definition.get("triggers") or [] if t.get("triggerType") == "continuousIntegration"), None)
    is_yaml = (definition.get("process") or {}).get("type") == YAML_PROCESS_TYPE
    ui_override = ci is not None and ci.get("settingsSourceType") == 1  # trigger overridden in the pipeline UI
    if is_yaml and not ui_override:
        findings.extend(_yaml_findings(yaml_text, branch))
    else:
        findings.extend(_classic_findings(ci, branch))
    return findings


def _as_list(value) -> list:
    return [value] if isinstance(value, str) else list(value or [])


def _actions_yaml_findings(yaml_text: Optional[str], branch: str) -> list[str]:
    if yaml_text is None:
        return ["The workflow's YAML file could not be read, so its 'on:' section was not checked."]
    try:
        cfg = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return ["The workflow's YAML file could not be parsed, so its 'on:' section was not checked."]
    if not isinstance(cfg, dict):
        return []
    on = cfg.get("on", cfg.get(True))  # YAML 1.1 reads a bare `on:` key as the boolean True
    if on is None:
        return ["The workflow YAML has no 'on:' section."]
    events = list(on) if isinstance(on, (dict, list)) else [on]
    if "push" not in events:
        return [f"The workflow does not run on push (it runs on: {', '.join(map(str, events))}), so a merge never starts it."]

    push = on.get("push") if isinstance(on, dict) else None
    if not isinstance(push, dict):
        return []
    findings: list[str] = []
    include, exclude = _as_list(push.get("branches")), _as_list(push.get("branches-ignore"))
    if not branch_matches(branch, include, exclude):
        findings.append(f"The workflow's push trigger does not cover branch '{branch}' (branches: {include or 'all'}, branches-ignore: {exclude or 'none'}).")
    if push.get("paths") or push.get("paths-ignore"):
        findings.append("The push trigger has path filters: a merge only starts the workflow if it changes matching files.")
    return findings


def diagnose_no_workflow_run(workflow: dict, yaml_text: Optional[str], branch: str, commit_message: str) -> list[str]:
    """Plain-language reasons a merge into `branch` did not start a GitHub Actions workflow. Empty if none is found."""
    findings: list[str] = []
    state = workflow.get("state") or "active"
    if state != "active":
        findings.append(f"The workflow is {state.replace('_', ' ')}; disabled workflows do not start runs.")
    if _SKIP_ACTIONS.search(commit_message or ""):
        findings.append("The merge commit message contains a skip-CI marker such as [skip ci].")
    findings.extend(_actions_yaml_findings(yaml_text, branch))
    return findings
