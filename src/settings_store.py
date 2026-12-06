from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional

import keyring
import keyring.errors

from devops import provider_name
from llm_client import AUTODETECT_ORDER
SECRET_SERVICE = "dev-workflow-agent"
MASK_HINT_MIN_LEN = 20  # only reveal the last 4 chars of long tokens
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

LLM_PROVIDER_OPTIONS = (
    ("auto", "Auto-detect from configured credentials"),
    ("databricks", "Databricks"),
    ("azure_openai", "Azure OpenAI"),
    ("openai", "OpenAI"),
    ("anthropic", "Anthropic (Claude)"),
    ("gemini", "Google Gemini"),
    ("openrouter", "OpenRouter"),
    ("ollama", "Ollama (local)"),
    ("openai_compatible", "Other OpenAI-compatible server"),
    ("none", "None - demo sequence (no LLM)"),
)

DEVOPS_PROVIDER_OPTIONS = (
    ("", "Choose a provider..."),
    ("azure_devops", "Azure DevOps"),
    ("github", "GitHub"),
)

SELECT_OPTIONS = {
    "LLM_PROVIDER": LLM_PROVIDER_OPTIONS,
    "DEVOPS_PROVIDER": DEVOPS_PROVIDER_OPTIONS,
}


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    section: str  # llm | jira | devops
    secret: bool = False
    providers: tuple[str, ...] = ()  # fields that belong to one LLM or DevOps provider: the providers they apply to
    kind: str = "text"  # text | url | select
    https_only: bool = False
    placeholder: str = ""
    help: str = ""


FIELDS: tuple[Field, ...] = (
    Field("LLM_PROVIDER", "Provider", "llm", kind="select"),
        Field("LLM_MODEL", "Shared model fallback (optional)", "llm",
            help="Used only when the selected provider's model field is blank. OpenAI-compatible providers require a model name."),
    # Databricks
    Field("DATABRICKS_HOST", "Workspace URL", "llm", providers=("databricks",), kind="url", https_only=True,
          placeholder="https://your-workspace.azuredatabricks.net"),
    Field("DATABRICKS_TOKEN", "Access token", "llm", secret=True, providers=("databricks",)),
    Field("DATABRICKS_MODEL_ENDPOINT", "Serving endpoint", "llm", providers=("databricks",),
          placeholder="databricks-claude-sonnet-5"),
    # Azure OpenAI
    Field("AZURE_OPENAI_ENDPOINT", "Endpoint", "llm", providers=("azure_openai",), kind="url", https_only=True,
          placeholder="https://your-resource.openai.azure.com/"),
    Field("AZURE_OPENAI_API_KEY", "API key", "llm", secret=True, providers=("azure_openai",),
          help="Leave empty to sign in with Entra ID (az login / managed identity)."),
    Field("AZURE_OPENAI_API_VERSION", "API version", "llm", providers=("azure_openai",), placeholder="2024-10-21"),
    Field("AZURE_OPENAI_DEPLOYMENT", "Deployment name", "llm", providers=("azure_openai",), placeholder="gpt-4o-mini"),
    # OpenAI
    Field("OPENAI_API_KEY", "API key", "llm", secret=True, providers=("openai",)),
    Field("OPENAI_MODEL", "Model", "llm", providers=("openai",), placeholder="gpt-4o-mini"),
    # Anthropic
    Field("ANTHROPIC_API_KEY", "API key", "llm", secret=True, providers=("anthropic",)),
    Field("ANTHROPIC_MODEL", "Model", "llm", providers=("anthropic",), placeholder="claude-sonnet-4-5"),
    # Gemini
    Field("GEMINI_API_KEY", "API key", "llm", secret=True, providers=("gemini",)),
    Field("GEMINI_MODEL", "Model", "llm", providers=("gemini",), placeholder="gemini-3.5-flash"),
    # OpenRouter
    Field("OPENROUTER_API_KEY", "API key", "llm", secret=True, providers=("openrouter",)),
    Field("OPENROUTER_MODEL", "Model", "llm", providers=("openrouter",), placeholder="openai/gpt-4o-mini"),
    # Ollama
    Field("OLLAMA_BASE_URL", "Base URL", "llm", providers=("ollama",), kind="url",
          placeholder="http://localhost:11434/v1"),
    Field("OLLAMA_MODEL", "Model", "llm", providers=("ollama",), placeholder="llama3.1"),
    # Generic OpenAI-compatible
    Field("LLM_BASE_URL", "Base URL", "llm", providers=("openai_compatible",), kind="url",
          placeholder="https://api.groq.com/openai/v1"),
    Field("LLM_API_KEY", "API key", "llm", secret=True, providers=("openai_compatible",)),
    # Jira
    Field("JIRA_BASE_URL", "Jira URL", "jira", kind="url", https_only=True, placeholder="https://your-org.atlassian.net"),
    Field("JIRA_USER_EMAIL", "Account email", "jira"),
    Field("JIRA_API_TOKEN", "API token", "jira", secret=True,
          help="Create at id.atlassian.com > Security > API tokens."),
    # Source control and pipeline (Azure DevOps or GitHub)
    Field("DEVOPS_PROVIDER", "Provider", "devops", kind="select"),
    # Azure DevOps
    Field("AZURE_DEVOPS_ORG_URL", "Organization URL", "devops", providers=("azure_devops",), kind="url", https_only=True,
          placeholder="https://dev.azure.com/your-org"),
    Field("AZURE_DEVOPS_PROJECT", "Project", "devops", providers=("azure_devops",)),
    Field("AZURE_DEVOPS_REPO", "Repository", "devops", providers=("azure_devops",)),
    Field("AZURE_DEVOPS_DEFAULT_BRANCH", "Default branch", "devops", providers=("azure_devops",), placeholder="main"),
        Field("AZURE_DEVOPS_APP_FOLDER", "App folder in repo", "devops", providers=("azure_devops",),
            placeholder="Blank = repository root", help="Optional. Set a subfolder to limit files read and edited by the LLM."),
    Field("AZURE_DEVOPS_PIPELINE_NAME", "Pipeline name", "devops", providers=("azure_devops",)),
    Field("AZURE_DEVOPS_PIPELINE_WAIT_MINUTES", "Minutes to wait for the pipeline to start", "devops",
          providers=("azure_devops",), kind="number", placeholder="3",
          help="After the merge, how long to wait for a run before warning that none was triggered (1-30)."),
    Field("AZURE_DEVOPS_PIPELINE_TIMEOUT_MINUTES", "Minutes to follow a pipeline run", "devops",
          providers=("azure_devops",), kind="number", placeholder="120",
          help="Stop waiting for the DEV stage (including approvals) after this long (5-720)."),
    # GitHub
    Field("GITHUB_TOKEN", "Access token", "devops", secret=True, providers=("github",),
          help="Personal access token with repo and workflow access. Reviewers must use a different account: GitHub does not let a PR author approve their own PR."),
    Field("GITHUB_REPO", "Repository", "devops", providers=("github",), placeholder="owner/name"),
    Field("GITHUB_API_URL", "API URL (GitHub Enterprise only)", "devops", providers=("github",), kind="url", https_only=True,
          placeholder="https://api.github.com", help="Leave empty for github.com. For GitHub Enterprise Server use https://HOST/api/v3."),
    Field("GITHUB_DEFAULT_BRANCH", "Default branch", "devops", providers=("github",), placeholder="main"),
        Field("GITHUB_APP_FOLDER", "App folder in repo", "devops", providers=("github",),
            placeholder="Blank = repository root", help="Optional. Set a subfolder to limit files read and edited by the LLM."),
    Field("GITHUB_WORKFLOW", "Workflow (file name or name)", "devops", providers=("github",), placeholder="deploy.yml",
          help="The GitHub Actions workflow to follow after the merge. Leave empty to skip the deploy step."),
    Field("GITHUB_DEPLOY_JOB", "Job to wait for (optional)", "devops", providers=("github",), placeholder="deploy-dev",
          help="Finish when this job completes, instead of the whole workflow run."),
    Field("GITHUB_WORKFLOW_WAIT_MINUTES", "Minutes to wait for the workflow to start", "devops",
          providers=("github",), kind="number", placeholder="3",
          help="After the merge, how long to wait for a run before warning that none was triggered (1-30)."),
    Field("GITHUB_WORKFLOW_TIMEOUT_MINUTES", "Minutes to follow a workflow run", "devops",
          providers=("github",), kind="number", placeholder="120",
          help="Stop waiting for the run (including environment approvals) after this long (5-720)."),
)

_BY_KEY = {f.key: f for f in FIELDS}

# Fields the code cannot run without, and the provider choices that need them ("*" = always).
REQUIRED_FOR: dict[str, tuple[str, ...]] = {
    "DATABRICKS_HOST": ("databricks",),
    "DATABRICKS_TOKEN": ("databricks",),
    "AZURE_OPENAI_ENDPOINT": ("azure_openai",),  # no key means Entra ID sign-in
    "OPENAI_API_KEY": ("openai",),
    "ANTHROPIC_API_KEY": ("anthropic",),
    "GEMINI_API_KEY": ("gemini",),
    "OPENROUTER_API_KEY": ("openrouter",),
    "LLM_BASE_URL": ("openai_compatible",),
    "JIRA_BASE_URL": ("*",),
    "JIRA_USER_EMAIL": ("*",),
    "JIRA_API_TOKEN": ("*",),
    "DEVOPS_PROVIDER": ("*",),
    "AZURE_DEVOPS_ORG_URL": ("azure_devops",),
    "AZURE_DEVOPS_PROJECT": ("azure_devops",),
    "AZURE_DEVOPS_REPO": ("azure_devops",),
    "GITHUB_TOKEN": ("github",),
    "GITHUB_REPO": ("github",),
}


def section_provider(section: str, env: Mapping[str, str]) -> str:
    """The provider that decides which fields of a section apply: '' = none chosen, '*' = section has no providers."""
    if section == "llm":
        if (env.get("USE_LLM") or "").lower() != "true":
            return "none"
        return (env.get("LLM_PROVIDER") or "").strip().lower() or "auto"
    if section == "devops":
        return provider_name(env)
    return "*"


def missing_required(section: str, env: Mapping[str, str]) -> list[Field]:
    """Required fields of a section that have no value in env."""
    provider = section_provider(section, env)
    missing = []
    for f in FIELDS:
        needed_for = REQUIRED_FOR.get(f.key, ())
        if f.section != section or not needed_for:
            continue
        if f.kind == "select":  # the provider choice itself
            if not provider:
                missing.append(f)
        elif ("*" in needed_for or provider in needed_for) and not (env.get(f.key) or "").strip():
            missing.append(f)
    if section == "llm" and provider == "auto" and not any(all(env.get(k) for k in keys) for _, keys in AUTODETECT_ORDER):
        missing.append(_BY_KEY["LLM_PROVIDER"])
    return missing


def missing_message(f: Field) -> str:
    if f.key == "LLM_PROVIDER":
        return "Auto-detect found no credentials. Choose a provider and fill in its required fields."
    return "Choose a provider." if f.kind == "select" else "Required."


class SettingsError(ValueError):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


class SecureStorageUnavailable(RuntimeError):
    pass


class SettingsWriteError(RuntimeError):
    pass


def default_data_dir() -> Path:
    """Per-user app folder, outside the project (which may be cloud-synced). AGENT_DATA_DIR overrides it."""
    override = os.environ.get("AGENT_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "DevWorkflowAgent"


class KeyringSecrets:
    """Secrets live in the OS credential store (Windows Credential Manager / macOS Keychain / Secret Service)."""

    def available(self) -> tuple[bool, str]:
        backend = keyring.get_keyring()
        name = f"{type(backend).__module__}.{type(backend).__name__}"
        return ("fail" not in name.lower() and "null" not in name.lower()), name

    def get(self, key: str) -> Optional[str]:
        try:
            return keyring.get_password(SECRET_SERVICE, key)
        except keyring.errors.KeyringError:
            return None

    def set(self, key: str, value: str) -> None:
        try:
            keyring.set_password(SECRET_SERVICE, key, value)
        except keyring.errors.KeyringError as e:
            raise SecureStorageUnavailable("No secure credential store is available on this machine.") from e

    def delete(self, key: str) -> None:
        try:
            keyring.delete_password(SECRET_SERVICE, key)
        except keyring.errors.PasswordDeleteError:
            pass
        except keyring.errors.KeyringError as e:
            raise SecureStorageUnavailable("No secure credential store is available on this machine.") from e


@dataclass
class SettingsStore:
    data_dir: Path
    secrets: KeyringSecrets = field(default_factory=KeyringSecrets)

    @property
    def _path(self) -> Path:
        return self.data_dir / "settings.json"

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        # Only known, non-secret keys are ever read back from disk.
        return {k: v for k, v in data.items() if k in _BY_KEY and not _BY_KEY[k].secret and isinstance(v, str)}

    def _save(self, data: dict[str, str]) -> None:
        tmp = ""
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=self.data_dir, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self._path)
        except OSError as e:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            raise SettingsWriteError(
                f"Could not save settings to {self._path} ({e.strerror or type(e).__name__}). "
                "Set AGENT_DATA_DIR to a folder you can write to and restart the server."
            ) from e

    def _validate(self, key: str, value: str) -> Optional[str]:
        f = _BY_KEY[key]
        if _CONTROL_CHARS.search(value):
            return "Contains invalid characters."
        if len(value) > (4096 if f.secret else 500):
            return "Too long."
        if f.kind == "select" and value and value not in {o[0] for o in SELECT_OPTIONS[key]}:
            return "Unknown option."
        if f.kind == "number" and value and not (re.fullmatch(r"\d{1,4}", value) and int(value) >= 1):
            return "Enter a whole number of minutes (1 or more)."
        if f.kind == "url" and value:
            pattern = r"^https://[^\s/]+" if f.https_only else r"^https?://[^\s/]+"
            if not re.match(pattern, value):
                return "Must start with https://" if f.https_only else "Must start with http:// or https://"
        return None

    def update(self, values: dict[str, str], clear: list[str], section: Optional[str] = None) -> None:
        errors: dict[str, str] = {}
        for key in [*values, *clear]:
            if key not in _BY_KEY:
                errors[key] = "Unknown setting."
            elif section and _BY_KEY[key].section != section:
                errors[key] = "Not part of this section."
        for key, value in values.items():
            if key in _BY_KEY and not isinstance(value, str):
                errors[key] = "Must be text."
            elif key in _BY_KEY:
                msg = self._validate(key, value.strip())
                if msg:
                    errors[key] = msg
        if errors:
            raise SettingsError(errors)

        if section:  # a section can only be saved complete
            for f in missing_required(section, self.effective_env(values, clear)):
                errors[f.key] = missing_message(f)
            if errors:
                raise SettingsError(errors)

        stored = self._load()
        for key, value in values.items():
            value = value.strip()
            if _BY_KEY[key].secret:
                if value:  # an empty secret means "keep the current one"
                    self.secrets.set(key, value)
            elif value:
                stored[key] = value
            else:
                stored.pop(key, None)
        for key in clear:
            if _BY_KEY[key].secret:
                self.secrets.delete(key)
            else:
                stored.pop(key, None)
        self._save(stored)

    def _env_value(self, key: str) -> str:
        return os.environ.get(key, "")

    def public_view(self) -> dict:
        """Everything the UI needs. Secret values are never included, only whether one is set."""
        stored = self._load()
        available, backend = self.secrets.available()
        fields = []
        for f in FIELDS:
            item: dict = {
                "key": f.key, "label": f.label, "section": f.section, "secret": f.secret,
                "providers": list(f.providers), "kind": f.kind, "placeholder": f.placeholder, "help": f.help,
                "required_for": list(REQUIRED_FOR.get(f.key, ())),
            }
            if f.secret:
                value = self.secrets.get(f.key) or ""
                if value:
                    item.update(configured=True, source="ui")
                    if len(value) >= MASK_HINT_MIN_LEN:
                        item["hint"] = value[-4:]
                else:
                    item.update(configured=bool(self._env_value(f.key)), source="env" if self._env_value(f.key) else "unset")
            else:
                if f.key in stored:
                    item.update(value=stored[f.key], source="ui")
                elif self._env_value(f.key):
                    item.update(value=self._env_value(f.key), source="env")
                else:
                    item.update(value="", source="unset")
            fields.append(item)
        if "LLM_PROVIDER" not in stored and not self._env_value("LLM_PROVIDER"):
            for item in fields:
                if item["key"] == "LLM_PROVIDER":
                    item["value"] = "auto" if self._env_value("USE_LLM").lower() == "true" else "none"
        for item in fields:
            if item["key"] == "DEVOPS_PROVIDER" and not item["value"]:
                item["value"] = provider_name(self.effective_env())  # inferred from existing Azure DevOps / GitHub settings
        return {
            "fields": fields,
            "select_options": {
                key: [{"value": v, "label": l} for v, l in options] for key, options in SELECT_OPTIONS.items()
            },
            "secure_storage": {"available": available, "backend": backend},
        }

    def effective_env(self, pending: Optional[dict[str, str]] = None, pending_clear: Iterable[str] = ()) -> dict[str, str]:
        """Settings overlay on top of process environment (.env). Used to run the agent; never sent to the browser.
        pending / pending_clear show the result of an update that has not been saved yet."""
        env: dict[str, str] = {k: v for k, v in os.environ.items()}
        stored = self._load()
        new_secrets: dict[str, str] = {}
        removed_secrets: set[str] = set()
        for key, value in (pending or {}).items():
            value = value.strip()
            if _BY_KEY[key].secret:
                if value:
                    new_secrets[key] = value
            elif value:
                stored[key] = value
            else:
                stored.pop(key, None)
        for key in pending_clear:
            if _BY_KEY[key].secret:
                removed_secrets.add(key)
            else:
                stored.pop(key, None)
        env.update({k: v for k, v in stored.items() if v})
        for f in FIELDS:
            if f.secret:
                value = new_secrets.get(f.key) or (None if f.key in removed_secrets else self.secrets.get(f.key))
                if value:
                    env[f.key] = value
        if "LLM_PROVIDER" in stored:
            provider = stored["LLM_PROVIDER"]
            if provider == "none":
                env["USE_LLM"] = "false"
                env.pop("LLM_PROVIDER", None)
            elif provider == "auto":
                env["USE_LLM"] = "true"
                env.pop("LLM_PROVIDER", None)
            else:
                env["USE_LLM"] = "true"
        return env

    def secret_values(self, env: Mapping[str, str]) -> list[str]:
        """Secret strings to scrub from anything shown in the UI."""
        values = [env[f.key] for f in FIELDS if f.secret and len(env.get(f.key, "")) >= 6]
        return sorted(set(values), key=len, reverse=True)
