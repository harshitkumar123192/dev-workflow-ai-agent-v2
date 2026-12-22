# DevFlow AI Agent

**Version:** v2.0 — Web Edition

An extensible framework for coordinating AI-assisted software delivery from Jira story to
reviewed pull request and release gate. The current implementation is a local-first Python
application with a web UI and terminal entry point.

It connects Jira, a configurable LLM provider, and either Azure DevOps or GitHub for source
control, pull requests, review, merge, and CI/CD monitoring. Human approval remains part of
the workflow.

---

## The workflow the agent executes

This mirrors exactly what you do manually today:

```
0.  load_story             Fetch the story from Jira by key
1.  analyze_story          Read the Jira story, extract acceptance criteria
2.  create_feature_branch  Branch off main  →  feature/ABC-123
3.  apply_code_change      Implement the code change on the feature branch
4.  run_tests              Generate an LLM-based test assessment before pushing
5.  commit_and_push        Commit + push the feature branch to remote
6.  create_pr              Open PR: feature/ABC-123 → main, request review
7.  wait_for_review        ← human-in-the-loop gate (you are the reviewer)
      ↳ CHANGES_REQUESTED  → address_review_comments → run_tests
                             → commit_and_push → wait_for_review (loop)
      ↳ APPROVED           → continue
8.  merge_pr               Merge the approved PR into main
9.  deploy                 Wait for the pipeline run built from the merge commit; follow it to DEV
10. done
```

---

## Workflow architecture

### Run context

The orchestrator supplies completed actions to each model decision, allowing it to select
the next workflow action using run history rather than a step counter alone.

### Human-controlled review

The workflow pauses for PR review, routes requested changes back through the model, and
continues after the configured source-control provider reports approval.

### Model-provider interface

The `LLMClient` interface supports several providers through a common completion API, with
a native adapter for Anthropic. One provider is selected per run; this is provider choice,
not parallel multi-model execution.

### Model compatibility

The client accommodates common differences in token parameters and response formats across
providers. Model behavior and output quality still vary by provider and model.

---

## Stack

| Layer            | Technology                                      |
|------------------|-------------------------------------------------|
| LLM providers    | Databricks, Azure OpenAI, OpenAI, Anthropic, Gemini, OpenRouter, Ollama, any OpenAI-compatible server (`LLM_PROVIDER`) |
| LLM (fallback)   | Hard-coded decision sequence when `USE_LLM=false` |
| Target code      | Application source under a configurable repository folder |
| Source control   | Azure DevOps Git or GitHub (`DEVOPS_PROVIDER`)  |
| Work tracking    | Jira Cloud (any project your account can see)   |
| Web UI           | FastAPI + plain HTML/JS (live progress over Server-Sent Events) |
| Secrets          | OS credential store via `keyring`               |
| IDE              | VS Code                                         |

---

## Project structure

```
src/
  server.py          Web UI backend (FastAPI): settings, Jira lookups, runs, live events
  web/               UI: index.html, app.js, style.css
  main.py            Terminal entry point (prints the same events the UI shows)
  engine.py          Workflow loop; emits step/log/link/awaiting-human events; cancellable
  runs.py            Background runs, event history, secret redaction
  settings_store.py  Settings schema; secrets in the OS credential store, the rest in settings.json in the per-user app folder
  integrations.py    Jira client (story, boards) and connection tests for LLM, Jira, ADO / GitHub
  devops.py          DevOps provider interface (PR, review, merge, deploy) and the factory that picks one
  devops_azure.py    Azure DevOps provider: Git/PR REST API, Azure Pipelines
  devops_github.py   GitHub provider: pull requests, reviews, merge, GitHub Actions
  pipeline_diag.py   Explains why a merge did not trigger the pipeline or workflow (trigger filters, disabled, [skip ci])
  agent_core.py      Decision prompt + parsing (decide_next_action)
  llm_client.py      Provider-agnostic LLMClient
  tools.py           Workflow tools: Jira, LLM code change and tests, git; PR/merge/deploy go through the DevOps provider
.env                 Optional fallback configuration (gitignored, never commit)
.env.example         Template showing all supported variables
requirements.txt     Python dependencies
```

---

## Getting started

### 1. Install dependencies

Developed and tested on Python 3.12. Use 3.10 or newer; macOS's built-in `python3` is often 3.9 and
may fail, so install a newer one first (`brew install python@3.12`).

```powershell
pip install -r requirements.txt
```

On macOS or Linux use `python3` and a virtual environment:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python src/server.py        # inside the venv, `python` works
```

The agent also needs `git` (macOS: `brew install git`) and the Azure CLI, which is not part of
`requirements.txt`. Install it once: macOS `brew install azure-cli`, Windows `winget install Microsoft.AzureCLI`,
then restart the server. Sign in with the **Sign in to Azure** button in Settings, or run `az login`.

### 2. Choose how to configure

- **Web UI (recommended):** `python src/server.py`, open http://localhost:8765, and fill in the
  Settings tab. A fresh install starts empty and shows a "Finish setup" checklist; nothing is
  shared between machines. See [Web UI](#web-ui).
- **`.env` file (terminal agent):** copy `.env.example` to `.env` (below). `python src/main.py` reads it.
  The web UI ignores `.env` unless you start it with `AGENT_USE_DOTENV=1`.

The agent drives real systems (Jira, your Azure DevOps repo, an LLM) and has no offline
mode. With `USE_LLM=false` it follows a fixed demo sequence, but `apply_code_change`
needs an LLM, so that run stops there.

### 3. Example `.env` (Databricks)

Copy `.env.example` to `.env` and fill in:

```
# LLM
DATABRICKS_HOST=https://your-workspace.azuredatabricks.net
DATABRICKS_TOKEN=your_personal_access_token
DATABRICKS_MODEL_ENDPOINT=databricks-claude-sonnet-5
USE_LLM=true

# Jira
JIRA_BASE_URL=https://your-org.atlassian.net
JIRA_USER_EMAIL=your@email.com
JIRA_API_TOKEN=your_jira_api_token
JIRA_ISSUE_KEY=ABC-123

# Azure DevOps
AZURE_DEVOPS_ORG_URL=https://dev.azure.com/your-org
AZURE_DEVOPS_PROJECT=your-project
AZURE_DEVOPS_REPO=your-repo
AZURE_DEVOPS_DEFAULT_BRANCH=main
AZURE_DEVOPS_APP_FOLDER=app
AZURE_DEVOPS_PIPELINE_NAME=your-pipeline-name
```

> **ADO authentication**: The agent uses `AzureCliCredential` — no PAT needed.
> Run `az login` once before starting the agent and it will obtain AAD bearer tokens automatically.

Getting the token: Databricks → top-right avatar → Settings → Developer
→ Access tokens → Generate new token.

Getting the endpoint name: Databricks → Serving → click the Claude Sonnet 5
row — the full name is shown at the top of the detail page.

```powershell
python src/main.py
# [LLM] Using databricks: databricks-claude-sonnet-5
```

### 4. Other LLM providers

Set `LLM_PROVIDER` (UI: Settings > Language model). If it is unset, the first provider that
has credentials is used, in this order: Databricks, Azure OpenAI, OpenAI, Anthropic, Gemini,
OpenRouter, generic. Provider-specific model settings take precedence; `LLM_MODEL` is a shared
fallback used only when that provider's model setting is blank.

| `LLM_PROVIDER`      | Required settings                                             | Default model              |
|---------------------|---------------------------------------------------------------|----------------------------|
| `databricks`        | `DATABRICKS_HOST`, `DATABRICKS_TOKEN`                         | `databricks-claude-sonnet-5` |
| `azure_openai`      | `AZURE_OPENAI_ENDPOINT` + `AZURE_OPENAI_API_KEY` (or Entra ID sign-in if no key) | deployment `gpt-4o-mini` |
| `openai`            | `OPENAI_API_KEY`                                              | `gpt-4o-mini`              |
| `anthropic`         | `ANTHROPIC_API_KEY`                                           | `claude-sonnet-4-5`        |
| `gemini`            | `GEMINI_API_KEY`                                              | `gemini-3.5-flash`         |
| `openrouter`        | `OPENROUTER_API_KEY`                                          | `openai/gpt-4o-mini`       |
| `ollama`            | optional `OLLAMA_BASE_URL`                                    | `llama3.1`                 |
| `openai_compatible` | `LLM_BASE_URL`, `LLM_MODEL` (+ `LLM_API_KEY`) — vLLM, LM Studio, LiteLLM, Groq, Together, Mistral, DeepSeek | — |

Model access depends on your account. For example, `gemini-3.1-pro-preview` returned a quota
error on a free-tier key (billing required), and `gemini-2.5-flash` is no longer offered to
new accounts. In Settings, save the provider credentials and choose **Save settings and load models**
to fetch the catalog available to that account. Selecting an option fills the provider-specific
model field; the text field remains editable for custom IDs. Azure OpenAI deployment names are
entered manually. Finish with **Save and test** to verify the selected model before a run.
Only Databricks and Gemini have been tested live; the others are untested against real keys.

### 5. Choose Azure DevOps or GitHub

Set `DEVOPS_PROVIDER` (UI: Settings > Source control and pipeline) to `azure_devops` or `github`.
There is no default: if it is empty it is inferred from existing Azure DevOps or GitHub settings, and if
neither is set up the Run tab's setup checklist asks you to choose one.
The workflow is the same; only the branch/PR/merge/deploy calls differ. Jira stays the work tracker for both.

| Step            | `azure_devops`                          | `github`                                              |
|-----------------|------------------------------------------|-------------------------------------------------------|
| Sign-in         | Azure CLI (`az login`), no token         | Access token (`GITHUB_TOKEN`, stored in the OS credential store) |
| Repository      | `AZURE_DEVOPS_ORG_URL`, `_PROJECT`, `_REPO` | `GITHUB_REPO` (`owner/name`), optional `GITHUB_API_URL` for GitHub Enterprise Server |
| Pull request    | ADO Pull Requests API                    | GitHub Pull Requests API (squash merge)              |
| Review gate     | Reviewer votes                           | Reviews of the PR's latest commit (approve / request changes) |
| Deploy          | Azure Pipelines run for the merge commit, followed to the DEV stage | GitHub Actions run (`GITHUB_WORKFLOW`) for the merge commit, followed to completion or to `GITHUB_DEPLOY_JOB`; environment approvals are surfaced |

GitHub notes:

- Token scope: read/write on contents and pull requests, read on actions (classic PAT: `repo` and `workflow`).
- GitHub does not let a PR author approve their own PR, so the reviewer must use a different account than the token's.
- A review only counts if it is on the PR's current head commit, so after the agent pushes review fixes the reviewer must review again.
- Leave `GITHUB_WORKFLOW` empty to end the run after the merge.
- Only the GitHub path has been exercised against mocked API responses, not a live repository.

---

## Web UI

```powershell
pip install -r requirements.txt
python src/server.py          # then open http://localhost:8765
```

- **Run tab**: enter a Jira story key (works for any story your Jira account can see, across all boards), optionally pick one from a board (search boards by name, then search that board's stories by title or key), and start. Every step shows running / success / warning / error, polling output, and the links a human needs (Jira issue, pull request to review, pipeline run to approve).
- **Settings tab**: choose the LLM provider, enter and save its credentials, then use **Save settings and load models** to discover the models or endpoints available to that account. Select a result or enter a custom model name, then use **Save and test** to validate the selected model. Discovery runs through the local server with saved credentials; API keys are not sent from the browser directly to model providers. Azure OpenAI deployment names are entered manually. Choose Azure DevOps or GitHub for source control and use **Save and test** for Jira and the selected DevOps provider. Settings saved here override environment variables; anything not set falls back to real environment variables, and to the `.env` file only if you start the server with `AGENT_USE_DOTENV=1`.
- **Fresh on every machine**: settings and secrets are per user and per machine (credential store plus a per-user folder). A project folder that is copied or synced (for example through OneDrive) does not carry them over, and a `.env` file inside it is ignored by default. Settings has a note when a `.env` is present, and the Run tab shows a setup checklist and keeps Start run disabled until the language model, Jira, Azure DevOps and Azure sign-in are all ready.
- **Azure sign-in**: git and the Azure DevOps API use your Azure CLI sign-in. Settings > Azure DevOps shows whether you are signed in and has a **Sign in to Azure** button that runs `az login` for you (a browser window opens on the computer running the server). While a sign-in is waiting, a **Cancel sign-in** button appears (also after a page refresh) so you can stop it, for example if you closed the browser window, and start again. The Azure CLI is not in `requirements.txt`; install it separately (`brew install azure-cli` on macOS, `winget install Microsoft.AzureCLI` on Windows) and the red note in Settings shows these commands while it is missing. **Save and test** under Azure DevOps then checks that the repository is reachable, the default branch and the pipeline exist, and git is installed.
- **Secrets**: API keys and tokens are stored in the OS credential store (Windows Credential Manager, macOS Keychain, Linux Secret Service), never in the settings file. Non-secret settings live in a per-user folder outside the project (so they are not synced or committed): `%APPDATA%\DevWorkflowAgent` on Windows, `~/Library/Application Support/DevWorkflowAgent` on macOS, `~/.local/share/DevWorkflowAgent` on Linux. The server prints the exact folder on start; set `AGENT_DATA_DIR` to use another one, for example if saving fails with a permission error. The server never sends them to the browser; the UI only learns whether one is set (plus the last 4 characters of long tokens). Typed secrets are cleared from the page after saving, and anything shown in the UI is scrubbed of known secret values.
- **Local only**: the server binds to `127.0.0.1`, rejects unexpected `Host`/`Origin` headers, requires a per-start CSRF token on every write, and sends a strict Content-Security-Policy. Don't expose it on a network; a shared deployment needs real authentication and a vault such as Azure Key Vault.
- **Required fields**: fields marked with a red `*` in Settings must be filled before that section can be saved. Requirements follow the selected provider: Jira needs the URL, email and API token; Azure DevOps needs organization URL, project and repository; GitHub needs the token and `owner/name`; LLM providers need their credentials or endpoint (Azure OpenAI needs only its endpoint when using Entra ID; Ollama needs no credentials). OpenAI-compatible providers also need a model before **Save and test** or a run, but you can save the endpoint and key first, load models, and then choose one. The Run tab's **Finish setup** list shows anything still needed, and the server refuses to start until setup is complete.
- **Run history and navigation**: the page is addressed by the URL hash (`#/settings`), so refresh keeps you on the same tab and the browser's back/forward buttons switch between Run and Settings.
- **Run history**: redacted run summaries and event timelines are stored locally in
  `run_history.sqlite3` inside the per-user app data folder. The latest 25 runs are retained;
  unfinished runs are marked interrupted after an app restart. Use **Clear history** in the
  Run tab to delete saved history. Clearing is disabled while a run is active.

The terminal agent still works (`python src/main.py`), but it reads only `.env` and the process
environment, not the UI settings or the credential store.

---

## Integration status

Most tools in `src/tools.py` make real API calls. The table below shows the current state (Azure DevOps shown; GitHub equivalents are in the provider table above):

| Tool                    | Status | Integration                                              |
|-------------------------|--------|----------------------------------------------------------|
| `get_work_item`         | ✅ Live | Jira REST API v3  GET /rest/api/3/issue/{key}            |
| `create_feature_branch` | ✅ Live | git clone + git checkout -b via subprocess               |
| `apply_code_change`     | ✅ Live | LLM reads story, generates patch, writes files           |
| `run_tests`             | ✅ Live | LLM generates test cases and judges them against the changed files (pytest is not run) |
| `commit_and_push`       | ✅ Live | git add / commit / push via subprocess                   |
| `create_pr`             | ✅ Live | Azure DevOps Pull Requests REST API v7.1                 |
| `wait_for_review`       | ✅ Live | Polls ADO PR votes until approved or changes requested   |
| `address_review_comments` | ✅ Live | Fetches PR comments, LLM applies fix to files          |
| `merge_pr`              | ✅ Live | Completes (squash merges) the PR, then waits until ADO reports it `completed` and records the merge commit |
| `deploy`                | ✅ Live | Waits for a pipeline run built from that merge commit, follows it to the DEV stage; warns with likely reasons if no run starts |

The workflow ends when the DEV stage succeeds. There is no post-deploy health check.

### Unit tests

With the project virtual environment active, run the offline unit suite from the repository root:

```bash
python -m unittest discover -s tests -v
```

Coverage includes agent decision handling, Azure DevOps and GitHub pipeline diagnostics, and
run-history persistence, secret redaction, restart recovery, and retention. These unit tests do
not contact external services. They are separate from the agent's `run_tests` workflow step,
which creates an LLM-generated assessment and does not execute pytest against the target repo.

### Known limitations

- If the LLM cannot produce a valid assessment, `run_tests` reports assessment unavailable instead of marking changed files as passed. The workflow stops with a warning before pushing; file presence is not test evidence.
- Pipeline trigger checks (YAML `trigger:`, branch filters, paused pipeline, `[skip ci]`) are best-effort hints; the agent never queues a pipeline itself.
- Temporary clone directories are not cleaned up.
- Jira descriptions are flattened to top-level paragraphs, so lists and nested content are dropped.
- The terminal agent does not read the UI settings or credential store.

### Credentials checklist for .env

```
# LLM (pick one provider)
DATABRICKS_HOST=https://your-workspace.azuredatabricks.net
DATABRICKS_TOKEN=                      # Databricks → avatar → Settings → Developer → Access tokens
DATABRICKS_MODEL_ENDPOINT=databricks-claude-sonnet-5
USE_LLM=true

# Jira
JIRA_BASE_URL=https://your-org.atlassian.net
JIRA_USER_EMAIL=your@email.com
JIRA_API_TOKEN=                        # Atlassian account → Security → API tokens
JIRA_ISSUE_KEY=ABC-123                 # The specific story the agent should work on

# Azure DevOps
AZURE_DEVOPS_ORG_URL=https://dev.azure.com/your-org
AZURE_DEVOPS_PROJECT=your-project-name
AZURE_DEVOPS_REPO=your-repo-name
AZURE_DEVOPS_DEFAULT_BRANCH=main       # optional, defaults to main
AZURE_DEVOPS_APP_FOLDER=app            # optional scope; blank scans the repository root
AZURE_DEVOPS_PIPELINE_NAME=your-pipeline-name  # pipeline to monitor after merge

# ADO auth: uses AzureCliCredential — run 'az login' before starting the agent.
# No PAT required.
```

---

## Evolution opportunities

The current interfaces provide extension points for additional work-tracker and source-control
providers, direct execution of repository tests before PR creation, configurable policy and
audit controls, and specialist workflow agents. A hosted multi-user service is another possible
direction. These are roadmap opportunities, not current capabilities; each requires design,
implementation, and validation.

---

## Security notes

- Never commit `.env` — it is listed in `.gitignore`.
- Use short-lived PATs with the minimum required scopes.
- Regenerate any token shared outside of secure channels immediately.
- Prefer saving keys in the Settings tab (OS credential store) over `.env`, then remove them from `.env`.
- If this folder is synced (e.g. OneDrive), a plaintext `.env` is uploaded with it. Keep secrets out of it.
- Prefer sign-in over stored tokens where possible: `az login` for Azure DevOps, Entra ID for Azure OpenAI.
- Never expose the web UI on a network; it is built for `127.0.0.1` and a single user.
- For production: replace PATs with Azure Managed Identity or Key Vault references.

## Community and project docs

- [License](./LICENSE) — MIT
- [Contributing](./CONTRIBUTING.md) — local setup, tests, and pull requests
- [Roadmap](./ROADMAP.md) — possible future work
- [Code of Conduct](./CODE_OF_CONDUCT.md) — community expectations
- [Changelog](./CHANGELOG.md) — project evolution
- [Security policy](./SECURITY.md) — private vulnerability reporting
