# Code Walkthrough - DevFlow AI Agent v2.0

How the project works, file by file, and what happens during a real run of a story
(for example `HDSC-5928`).

The agent takes a Jira story and drives it through your delivery workflow: branch, code
change, tests, pull request, human review, merge, deploy. An LLM decides *which step comes
next*; plain Python tools do the work. You can drive it from a local web UI or from the
terminal. Both use the same engine and show the same step-by-step events.

---

## 1. The big picture

```
 Browser (web/)                         Terminal (main.py)
      |  HTTP + Server-Sent Events            |  prints events
      v                                       v
 server.py  --- settings_store.py        engine.Workflow  <------------------+
      |         (settings + secrets)           |  emits events               |
      |--- integrations.py (Jira, checks)      |                             |
      |                                        v                             |
      +--- runs.py (background runs)     agent_core.decide_next_action       |
                |                              |  asks the LLM               |
                +--> engine.Workflow           v                             |
                           |            llm_client.LLMClient  (any provider) |
                           v                                                 |
                     tools.DevWorkflowTools  --- Jira / Azure DevOps / git --+
```

| File | Role |
|---|---|
| `src/llm_client.py` | One `LLMClient.complete()` for every LLM provider |
| `src/agent_core.py` | `WorkItem`, `AgentDecision`, and `decide_next_action()` (the brain) |
| `src/tools.py` | `DevWorkflowTools`: the actual work (Jira, git, Azure DevOps, LLM edits) |
| `src/engine.py` | `Workflow`: the loop. Runs steps, reports progress as events |
| `src/main.py` | Terminal entry point. Prints the events |
| `src/runs.py` | Runs a `Workflow` in a background thread, stores events, scrubs secrets |
| `src/settings_store.py` | Settings schema, secrets in the OS credential store |
| `src/integrations.py` | Jira lookups (story, boards) and connection tests |
| `src/pipeline_diag.py` | Explains why a merge did not trigger the pipeline |
| `src/server.py` | FastAPI app: the API the UI talks to, plus security controls |
| `src/web/` | The UI: `index.html`, `app.js`, `style.css` |

How to start it:

```powershell
python src/server.py     # UI at http://localhost:8765
python src/main.py       # terminal; reads .env and the environment only
```

---

## 2. `llm_client.py` - one interface for every provider

`LLMClient(env=None, quiet=False)` reads its configuration from a mapping (default
`os.environ`). The UI passes its own merged mapping, so no global state is touched.

```
USE_LLM != true        ->  no backend; available == False  (demo sequence)
USE_LLM == true        ->  provider = LLM_PROVIDER, or the first with credentials:
                           databricks, azure_openai, openai, anthropic, gemini,
                           openrouter, openai_compatible
```

| Provider | How it is reached |
|---|---|
| `databricks` | OpenAI client at `<host>/serving-endpoints`, token as `api_key` |
| `azure_openai` | `AzureOpenAI`; API key, or Entra ID (`DefaultAzureCredential`) when no key is set |
| `openai` | `OpenAI` client |
| `anthropic` | Native `anthropic` SDK (`messages.create`) |
| `gemini` | OpenAI client at Google's OpenAI-compatible endpoint |
| `openrouter` | OpenAI client at `https://openrouter.ai/api/v1` |
| `ollama` | OpenAI client at `OLLAMA_BASE_URL` (default `http://localhost:11434/v1`) |
| `openai_compatible` | OpenAI client at `LLM_BASE_URL` (vLLM, LM Studio, LiteLLM, Groq, ...) |

All except Anthropic share one backend class, `_OpenAIChat`, because they speak the same
`chat.completions` API. Only `base_url` and `api_key` differ.

`complete(prompt, max_tokens=1000, temperature=0.0)` returns plain text. Two details worth
knowing:

- **Parameter fallback.** Some newer OpenAI models reject `max_tokens` or `temperature`.
  On that `BadRequestError` the client retries with `max_completion_tokens` and/or without
  `temperature`.
- **Content blocks.** Some providers return a list of blocks instead of a string; `_as_text`
  joins them.

The model is `LLM_MODEL` if set, else the provider's own setting (for example
`GEMINI_MODEL`), else a built-in default.

---

## 3. `agent_core.py` - the brain

```python
@dataclass
class WorkItem:  key: str; title: str; description: str
@dataclass
class AgentDecision:  action: str; reason: str
```

`decide_next_action(llm, work_item, completed_actions) -> AgentDecision`

**Without an LLM** (`llm.available` is false) it returns items from a fixed list, indexed
by `len(completed_actions)`. This is a demo sequence only; `apply_code_change` still needs
an LLM, so a run stops there.

**With an LLM** it sends one JSON prompt:

```python
{
  "story": {"key": ..., "title": ..., "description": ...},
  "completed_actions": [...last 12...],     # the full recent history
  "valid_next_actions": ["analyze_story", "create_feature_branch", ..., "done"],
  "instruction": "pick the single best NEXT action ... return ONLY JSON {action, reason}"
}
```

and parses `{"action": "...", "reason": "..."}` (stripping code fences if present).
`max_tokens` is 2000: thinking models (Gemini 3.x) spend this budget on reasoning before
answering, and 200 truncated the reply to `{"action": "`.

### Why `completed_actions` matters

LLMs are stateless. Each call starts with no memory, so the full history goes in every
time. Early on, passing only a step number made the agent loop forever on one step.

---

## 4. `tools.py` - the hands

### Construction

```python
DevWorkflowTools(llm=None, env=None, emit=None, cancel=None, issue_key="")
```

| Argument | Meaning |
|---|---|
| `llm` | The shared `LLMClient` (used for code changes, tests, review fixes) |
| `env` | Configuration mapping (default `os.environ`); no more direct `os.getenv` in the tools |
| `emit` | Callback that receives progress events (`log`, `link`, `awaiting_human`) |
| `cancel` | A `threading.Event`; `_sleep()` raises `Cancelled` when it is set |
| `issue_key` | The story to load; falls back to `JIRA_ISSUE_KEY` |

Helpers: `_log(msg)`, `_link(label, url)`, `_awaiting(kind, msg, url)` emit events;
`_sleep(seconds)` is a cancellable sleep used by every polling loop.

`ToolResult(ok, message)` is what each tool returns. `Cancelled` is raised when a run is
cancelled.

### The tools

| Method | What it does |
|---|---|
| `get_work_item()` | Validates the key (`ABC-123`), reads the Jira issue, converts the description to text, emits a Jira link. Clear errors for 401/403/404 |
| `analyze_story(item)` | Logs the story to the timeline |
| `create_feature_branch(item)` | `git clone` into a temp dir, then `git checkout -b feature/<KEY>` |
| `apply_code_change()` | Two LLM calls: pick files, then rewrite them (details below) |
| `run_tests()` | LLM writes and judges test cases from the story and changed files; builds a markdown table and an HTML report; attaches the report to Jira |
| `commit_and_push(item)` | `git add -A`, commit, `push --force-with-lease`; resets reviewer votes |
| `create_pr(item)` | Opens the PR (reuses an existing one on 409), posts the test table as a comment, emits a PR link |
| `wait_for_review()` | Emits an "action needed" event with the PR link, then polls votes every 30 s. Returns `CHANGES_REQUESTED: ...` or `APPROVED: ...` |
| `address_review_comments()` | LLM applies the reviewer's comment to the changed files |
| `merge_pr(item)` | Squash-completes the PR, then polls until ADO reports it `completed` (up to 2 min), records the merge commit and emits a link to it |
| `deploy()` | Waits for a pipeline run built from the merge commit, follows it to the DEV stage, emits run links and an approval prompt; if no run starts it returns a warning with likely reasons |

The last tool is `deploy()`: when the DEV stage succeeds the LLM picks `done`. There is no post-deploy
health check.

### Authentication

| Target | Method |
|---|---|
| Jira | HTTP Basic (email + API token) |
| Azure DevOps REST | Bearer token from `AzureCliCredential` (`az login`), cached until 5 minutes before expiry |
| git (clone/push) | The same bearer token, passed through environment variables (`GIT_CONFIG_*` `http.extraheader`) so it never appears in a command line; `GIT_TERMINAL_PROMPT=0` so a headless run never hangs on a prompt |
| LLM | Whatever the chosen provider needs, via `LLMClient` |

### `apply_code_change()` - two LLM calls

1. **Select files.** Every text file under the app folder (`AZURE_DEVOPS_APP_FOLDER`,
   default `app`) is listed with its first 150 characters. The LLM returns a JSON array of
   paths to change (`max_tokens` 2000).
2. **Rewrite them.** The full content of only those files is sent. The LLM returns
   `[{"rel_path": ..., "new_content": ...}]` with the complete new content (`max_tokens`
   8000). The files are written and remembered in `self._changed_files`.

### `run_tests()` - an LLM acts as QA

There is no pytest. The LLM generates 2-3 test cases per changed file and judges each
against the real file contents (`max_tokens` 4000). The agent builds the results into
a PR comment (markdown) and an HTML report attached to the Jira story. Empty, malformed
or unavailable assessments (including unreadable changed files) yield an explicit warning
in both reports, the terminal and UI. File presence is not a test result. The run stops
before pushing; actual evaluated failures retain their existing retry behavior during review.

### `commit_and_push()` - why `--force-with-lease`

Each run clones fresh, so its history can diverge from an earlier push of the same branch
and a plain push would be rejected. The agent fetches the remote branch, then pushes with
`--force-with-lease`, which only overwrites if the remote still matches what was fetched.
After pushing it sets every reviewer vote back to 0 so the reviewer must look again.

### `merge_pr()` - confirm the merge, record the commit

ADO completes a PR asynchronously, so a successful `PATCH` is not proof of a merge. The tool
polls the PR (every 3 s, up to 2 min) until `status` is `completed`. It stops with an error
if the PR is abandoned or its merge status is `conflicts`, `failure` or `rejectedByPolicy`.
It then stores the merge commit (`lastMergeCommit`) and the target branch, because `deploy()`
needs them.

### `deploy()` - only a run built from the merge commit counts

1. Finds the pipeline by name (`AZURE_DEVOPS_PIPELINE_NAME`).
2. Looks for a run on the target branch whose `sourceVersion` equals the merge commit, every
   10 s for `AZURE_DEVOPS_PIPELINE_WAIT_MINUTES` (default 3). An older run is never accepted,
   so a stale success cannot be mistaken for your deployment.
3. If none appears, it returns a **warning** (`ToolResult.warning`) and the run ends with
   status `warning`. See below.
4. Otherwise it polls the run's timeline every 30 s, reporting each running stage and emitting
   the run link plus an approval prompt when the DEV stage appears. It stops after
   `AZURE_DEVOPS_PIPELINE_TIMEOUT_MINUTES` (default 120) with a warning that the run may still
   be going.

Outcomes of the run it follows:

| Situation | Result |
|---|---|
| DEV stage `succeeded` / `succeededWithIssues` | success |
| Run `failed`, DEV stage failed | error |
| Run or DEV stage cancelled, or DEV stage skipped | error |
| Run finished but has no DEV stage | error listing the stages it did have (no endless polling) |
| Overall result `partiallySucceeded` | decided by the DEV stage itself |
| Wait for the run to start, or total follow time, runs out | warning |

#### "No pipeline triggered" diagnosis (`pipeline_diag.py`)

When no run starts, `deploy()` reads the pipeline definition, its YAML file at the merge
commit, and the merge commit message, then `diagnose_no_trigger()` lists likely reasons:

- the pipeline is paused or disabled;
- it builds a different repository;
- the commit message has a skip-CI marker such as `[skip ci]`;
- YAML pipelines: `trigger: none`, or the `trigger:` branch filters do not cover the target
  branch, plus a note when path filters exist;
- classic pipelines (or a YAML trigger overridden in the UI): no CI trigger, or branch filters
  that exclude the branch.

These are hints from what the API exposes, not a guarantee. If nothing explains it, the message
says so and mentions delays and branch policies. Reading the settings is best effort: if it
fails, the warning is still shown. The warning comes with a link to the pipeline and says the PR
is already merged and the pipeline can be run manually. The agent does not queue the pipeline
itself.

Example message:

```
No run of pipeline 'app-sdoh-onboard' was started for merge commit abcdef1 on 'main_agent_test' within 3 min.
Likely reasons:
- The pipeline YAML trigger does not cover branch 'main_agent_test' (include: ['main'], exclude: none).
- The YAML trigger has path filters: a merge only starts the pipeline if it changes matching files.
The PR is already merged. Open the pipeline to run it manually, or fix its trigger.
```

### Runtime state on the tools object

`_feature_branch`, `_clone_dir`, `_current_item`, `_pr_id`, `_changed_files`,
`_test_summary_md`, `_last_review_comment`, `_merge_commit`, `_merge_branch`,
`_pipeline_run_id`, and `timeline` (an audit list of everything done, returned at the end of a run).

---

## 5. `engine.py` - the loop

`Workflow(env, issue_key, emit, cancel).run()` returns `"success"`, `"failed"`,
`"warning"` or `"cancelled"`. `"warning"` means the run ended early without an error: for example the PR was
merged but no pipeline started.

```
run():
  build LLMClient and DevWorkflowTools from env
  emit run_started
  step: load_story                      (tools.get_work_item)
  loop:
      decision = decide_next_action(llm, item, completed)
      "done"  -> finish
      run the matching tool as a numbered step
      record the action in `completed`
  emit run_finished (with the tools' timeline)
```

### Steps and statuses

`_run_step(action, reason, fn)` numbers the step, emits `step_started`, runs the tool,
then emits `step_finished` with one of:

| Status | Meaning |
|---|---|
| `success` | The tool returned `ok=True` |
| `warning` | Not an error: reviewer asked for changes, tests failed during the post-review retry, or `deploy` found no pipeline run / timed out |
| `error` | The tool failed; the run stops |
| `cancelled` | The user cancelled while this step was running |

An exception inside a tool also closes the open step as `error` so the UI never shows it
spinning.

### Guards

- At most `MAX_STEPS = 40` steps, so a confused LLM cannot loop forever.
- The cancel event is checked before every step and inside every polling sleep.
- An unknown action from the LLM fails the run.

### `wait_for_review`

`CHANGES_REQUESTED` is a normal outcome, not a failure. The step finishes as `warning` and
`completed` gets `wait_for_review:changes_requested`; approval records
`wait_for_review:approved`. Any other failure (for example the PR status could not be
fetched) is a real `error`. The suffix is what tells the LLM what the reviewer decided.

### Enforced post-review sequence

When the LLM picks `address_review_comments`, the engine always follows it with the
steps that make the reviewer's vote count again, regardless of what the LLM would choose:

```
address_review_comments
  -> run_tests                    (unavailable assessment stops with a warning)
       if evaluated tests failed: refresh_story (re-read Jira) -> run_tests again
  -> commit_and_push              (resets reviewer votes)
```

`completed` then gains `address_review_comments`, `run_tests`, `commit_and_push`, and the
loop continues (normally back to `wait_for_review`).

---

## 6. Events

Every UI update and every terminal line comes from these events. `runs.py` adds an
increasing `id` and a timestamp `ts` to each.

| `type` | Fields | When |
|---|---|---|
| `run_started` | `issue_key`, `llm` | A run begins; `llm` is e.g. `gemini: gemini-3.5-flash` |
| `step_started` | `step`, `action`, `reason` | Before a tool runs |
| `step_finished` | `step`, `action`, `status`, `message` | After it |
| `log` | `step`, `message` | Polling output and sub-progress |
| `link` | `step`, `label`, `url` | Jira issue, pull request, pipeline run |
| `awaiting_human` | `step`, `kind`, `message`, `url` | `pr_review` or `deploy_approval`: a person must act |
| `run_finished` | `status`, `message`, `timeline` | The run ends |

---

## 7. `runs.py` - background runs and redaction

`RunManager.start(issue_key)` builds the effective configuration, starts a `Workflow` in a
daemon thread, and returns a `Run` holding the event list and a cancel `Event`.

Limits: 3 active runs, 25 retained runs, 3000 events per run. History is in memory only.

`Redactor` is applied to **every** event before it is stored. It replaces every known
secret value with `***`, plus `Bearer <token>` patterns and `user:pass@` in URLs. Anything
that reaches the browser has passed through it.

---

## 8. `settings_store.py` - configuration and secrets

`FIELDS` is the schema: each setting has a key (the same names as the `.env` variables), a
label, a section (`llm`, `jira`, `ado`), whether it is a secret, which LLM providers
it applies to, and validation hints (URL fields; `https` only for Jira, Azure DevOps,
Databricks and Azure OpenAI).

| Kind | Stored in |
|---|---|
| Secrets (API keys, tokens) | The OS credential store via `keyring` (Windows Credential Manager) |
| Everything else | `settings.json` in a per-user app folder outside the project: `%APPDATA%\DevWorkflowAgent` (Windows), `~/Library/Application Support/DevWorkflowAgent` (macOS), `~/.local/share/DevWorkflowAgent` (Linux). `AGENT_DATA_DIR` overrides it. Older project-folder settings are not read |

If the file cannot be written, `SettingsWriteError` becomes an HTTP 500 whose message names the file and
suggests `AGENT_DATA_DIR`, and the UI shows it. The file is written to a temp file in the same folder and
renamed into place, so a crash cannot leave a half-written file.

Precedence when a run starts (`effective_env()`): process environment, then non-secret UI
settings, then secrets from the credential store. UI settings win. The project's `.env` is part of
the process environment only when the server is started with `AGENT_USE_DOTENV=1`; by default
`server.py` does not load it, so a project folder copied from another machine starts empty. The
`LLM_PROVIDER` choice in the UI also decides `USE_LLM` (`none` turns the LLM off).

`integrations.readiness(env)` reports whether the language model, Jira and Azure DevOps settings exist
and whether the Azure CLI is signed in (a quick local `az account show`, cached for 15 s). The UI uses it
(`GET /api/readiness`) to show a "Finish setup" card and to keep Start run disabled until all four are
ready. `GET /api/settings` also reports whether a `.env` exists and whether it is used, so the Settings
page can say so.

`public_view()` is what the browser receives. For a secret it returns only
`configured`, `source` (`ui` / `env` / `unset`) and, for tokens of 20+ characters, the last
4 characters. The value itself is never returned. `update()` validates input (no control
characters, length limits, known keys only), writes non-secrets to disk and secrets to the
credential store, and treats a blank secret as "keep the current one".

---

## 9. `integrations.py` - Jira lookups and connection tests

`JiraClient(env)` makes read-only calls with the account's credentials:

| Method | Jira endpoint |
|---|---|
| `story(key)` | `GET /rest/api/3/issue/{key}` |
| `boards(start_at, name)` | `GET /rest/agile/1.0/board` (50 per page, optional name filter) |
| `board_issues(board_id, start_at, query)` | `GET /rest/agile/1.0/board/{id}/issue`; a non-empty `query` becomes a JQL filter (see below) |

A story key works across the whole Jira account (limited by that user's permissions).
Boards are only a convenient way to browse and pick one.

`story_jql(text)` turns the user's search text into JQL: an exact key like `ABC-123`
becomes `key = "ABC-123"`; anything else becomes a text search with a prefix match on the
last word (`text ~ "onboard*"`). Characters with special meaning in JQL text search are
stripped first, so user input cannot change the query's structure.

`check_jira`, `check_llm` and `check_ado` back the "Save and test" buttons. Errors become
short `IntegrationError` messages that never include credentials. `check_ado` gets an Azure token from
the CLI sign-in, then verifies the repository is reachable, the default branch exists, the pipeline
(if named) exists, and `git` is installed, so a typo shows up here instead of mid-run.

### Azure sign-in from the UI

Azure DevOps and git both rely on `az login`, so the page can manage it. The Azure CLI is installed
separately (`brew install azure-cli` on macOS, `winget install Microsoft.AzureCLI` on Windows), not through
`requirements.txt`; while `az` is missing, the Settings page shows a red note with those commands.

The module provides:

- `azure_status()` runs `az account show` and reports installed / signed in / user name (it never
  handles a token). Pass `max_age` to accept a recent cached answer.
- `azure_login_start()` runs the fixed command `az login` (no user input) in the background; the browser
  opens on the machine running the server. Only a device-code line (`.../devicelogin ...`) is kept from its
  output, so the page can show it when no browser is available. A second click while a login is running
  does nothing, and a login that nobody finishes is killed after 5 minutes.
- The Azure DevOps card in Settings shows the status, a **Sign in to Azure** / **Switch account** button
  and **Check again**, and polls every 2 s while a login is running.

Endpoints: `GET /api/azure/status`, `POST /api/azure/login` (the POST needs the CSRF token like every write).

---

## 10. `server.py` - the API

| Endpoint | Purpose |
|---|---|
| `GET /` | The page, with a per-start CSRF token injected |
| `GET /api/settings`, `PUT /api/settings` | Read and update settings (secrets write-only) |
| `POST /api/settings/test/{llm\|jira\|ado}` | Connection tests |
| `GET /api/azure/status`, `POST /api/azure/login` | Azure CLI sign-in state; start `az login` |
| `GET /api/readiness` | What a fresh install still needs |
| `GET /api/jira/story/{key}` | Look up a story |
| `GET /api/jira/boards`, `GET /api/jira/boards/{id}/issues` | Search boards by name; list and search (`q=`) the stories on a board |
| `POST /api/runs`, `GET /api/runs` | Start a run, list runs |
| `POST /api/runs/{id}/cancel` | Cancel a run |
| `GET /api/runs/{id}/events` | Server-Sent Events stream of a run |

The event stream replays everything from the start (or from `Last-Event-ID` on
reconnect), then sends new events as they happen, and finishes with `event: end`.

### Security controls

- Binds to `127.0.0.1` only. The app holds credentials and can push code.
- A middleware rejects any request whose `Host` is not `localhost:<port>` or
  `127.0.0.1:<port>` (blocks DNS rebinding).
- Writes (`POST`/`PUT`) must carry the CSRF token and, if present, an allowed `Origin`.
- Story keys are validated against `^[A-Z][A-Z0-9_]+-\d+$` (they end up in URLs, branch
  names and temp paths).
- Strict `Content-Security-Policy`, `X-Content-Type-Options`, `Referrer-Policy`, and
  `Cache-Control: no-store` on API responses.
- Auto-generated API docs are turned off.

---

## 11. `web/` - the UI

`app.js` opens an `EventSource` for the selected run and updates the page from the events
in section 6:

- `step_started` adds a step card with a spinner; `step_finished` swaps it for a check,
  cross or warning mark and shows the message and duration.
- `log` lines appear inside their step.
- `link` events become chips; `awaiting_human` events become a highlighted banner with an
  "Open" link and are greyed out once that step finishes.
- `run_finished` sets the final status and shows the timeline.

The **Start a run** card has two ways to choose a story: type the key, or open
"Or pick from a Jira board" and work through two steps. Step 1 searches boards by name as
you type (debounced). Choosing one shows it as a chip with a **Change** link and opens step
2, a story search over that board (title text or an exact key). Clicking a story fills the
key field, highlights it and looks it up. Out-of-date responses are ignored, so fast typing
never shows stale results. Every text input has a × button that clears it.

Everything dynamic is written with `textContent`; links are only used if they are
`http`/`https`. Secret inputs are `type=password`, are cleared after saving, and only
changed fields are sent.

---

## 12. Example: a run of `HDSC-5928`

Start from the UI (enter the key, press Start run). The server validates the key and
starts a background run. The events below are from a real run:

```
run_started    llm: gemini: gemini-3.5-flash
step 1  load_story            -> success   "HDSC-5928: Test Story ... Change the year from 2026 to 2028"
        link                  -> Jira HDSC-5928
step 2  analyze_story         -> success   "Acceptance criteria extracted."
step 3  create_feature_branch -> error     "CredentialUnavailableError: Please run 'az login' ..."
run_finished   failed
```

That run stopped at step 3 because Azure CLI was not signed in. With `az login` done, the
intended continuation is:

| Step | Action | What happens |
|---|---|---|
| 4 | `apply_code_change` | LLM picks the files containing the year and rewrites them |
| 5 | `run_tests` | LLM judges the change; report attached to Jira |
| 6 | `commit_and_push` | Branch `feature/HDSC-5928` pushed |
| 7 | `create_pr` | PR opened; link chip appears |
| 8 | `wait_for_review` | **Action needed** banner with the PR link; polls every 30 s |
| 9+ | review outcome | Approved: `merge_pr`, `deploy` (second banner for the DEV approval), `done`. Changes requested: the post-review sequence in section 5, then back to `wait_for_review` |

I have not run steps 4 and beyond against your repo yet.

---

## 13. Known limitations

- The run ends when the DEV stage succeeds; nothing checks that the deployed app actually responds.
- `run_tests` is an LLM-based code assessment, not execution of the target repository's
  tests. If an assessment is unavailable, it reports that explicitly and stops with a warning.
- File paths returned by the LLM are not checked to stay inside the cloned repo.
- `create_feature_branch` branches from whatever the clone checks out (the repo's default
  branch), while the PR targets `AZURE_DEVOPS_DEFAULT_BRANCH`.
- The pipeline trigger diagnosis is a best-effort hint, and the agent never queues a pipeline itself.
- Temp clone directories are not removed.
- Jira descriptions are flattened to top-level paragraphs; lists and nested content are lost.
- Run history is in memory; `main.py` ignores UI settings and the credential store.
- Only Databricks and Gemini have been tested with live keys.

---

## 14. Extending it

**Add an LLM provider.** In `llm_client.py` add its name to `SUPPORTED_PROVIDERS`, add a
branch in `_build_backend` (for an OpenAI-compatible service this is a few lines with its
`base_url`), and add its fields to `FIELDS` in `settings_store.py` so the UI shows them.

**Add a workflow step.** Add a method to `DevWorkflowTools` that returns `ToolResult` and
uses `_log`, `_link`, `_awaiting` and `_sleep` for progress; add the action name to
`valid_next_actions` in `agent_core.py`; add an `elif` for it in `Workflow._loop`. The UI
needs no change: it renders any action as a step.
