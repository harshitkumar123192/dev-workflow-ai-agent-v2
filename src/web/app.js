"use strict";

const csrf = document.querySelector('meta[name="csrf-token"]').content;
const $ = (id) => document.getElementById(id);
const KEY_RE = /^[A-Za-z][A-Za-z0-9_]+-\d+$/;

// All dynamic content goes through textContent / text nodes; never innerHTML.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

async function api(path, { method = "GET", body } = {}) {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await res.json(); } catch { /* non-JSON error body */ }
  if (!res.ok) {
    const err = new Error(typeof data?.detail === "string" ? data.detail : `Request failed (${res.status})`);
    err.errors = data?.errors;
    err.status = res.status;
    throw err;
  }
  return data;
}

function safeUrl(u) {
  try {
    const url = new URL(u);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch { return null; }
}

const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString();
const humanize = (s) => { const t = s.replace(/_/g, " "); return t.charAt(0).toUpperCase() + t.slice(1); };
function setNote(node, text, kind = "") { node.textContent = text; node.className = `note ${kind}`.trim(); }
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }

// Shows an x inside an input wrapper while it has text. Clearing fires a normal "input" event.
function attachClear(wrap) {
  const input = wrap.querySelector("input");
  const btn = wrap.querySelector(".clear-btn");
  const sync = () => { btn.hidden = !input.value; };
  input.addEventListener("input", sync);
  btn.addEventListener("click", () => {
    input.value = "";
    sync();
    input.dispatchEvent(new Event("input"));
    input.focus();
  });
  sync();
}
document.querySelectorAll(".input-wrap").forEach(attachClear);

/* ---------- Tabs (the URL hash keeps the page on refresh and makes back/forward work) ---------- */
const tabFromHash = () => (location.hash === "#/settings" ? "settings" : "run");

function showTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $("tab-run").hidden = name !== "run";
  $("tab-settings").hidden = name !== "settings";
  if (name === "settings") loadSettings();
  else refreshReadiness();
}

document.querySelectorAll(".tab").forEach((btn) =>
  btn.addEventListener("click", () => {
    const hash = `#/${btn.dataset.tab}`;
    if (location.hash === hash) showTab(btn.dataset.tab);
    else location.hash = hash; // fires hashchange
  })
);
window.addEventListener("hashchange", () => showTab(tabFromHash()));

/* ---------- First-run checklist ---------- */
let ready = false; // required settings exist; set by refreshReadiness()

function syncStart() {
  $("start").disabled = !(ready && KEY_RE.test(keyInput.value.trim()));
  $("start").title = ready ? "" : "Finish setup in Settings first";
}

async function refreshReadiness() {
  try {
    const items = await api("/api/readiness");
    const missing = items.filter((i) => !i.ok);
    ready = missing.length === 0;
    $("setup-card").hidden = ready;
    $("setup-list").replaceChildren(
      ...missing.map((i) => el("li", {}, el("strong", { text: i.label }), ` - ${i.hint}`))
    );
  } catch { /* leave the previous state */ }
  syncStart();
}
$("open-settings").addEventListener("click", () => document.querySelector('.tab[data-tab="settings"]').click());

/* ---------- Start a run ---------- */
const keyInput = $("story-key");
keyInput.addEventListener("input", () => {
  syncStart();
  setNote($("story-info"), "");
  markSelectedIssue();
});
keyInput.addEventListener("keydown", (e) => { if (e.key === "Enter") lookupStory(); });
$("lookup").addEventListener("click", lookupStory);

async function lookupStory() {
  const key = keyInput.value.trim().toUpperCase();
  if (!KEY_RE.test(key)) return setNote($("story-info"), "Story key must look like ABC-123.", "err");
  setNote($("story-info"), "Looking up...");
  try {
    const s = await api(`/api/jira/story/${encodeURIComponent(key)}`);
    const info = $("story-info");
    info.className = "note ok";
    info.replaceChildren(`${s.key} - ${s.summary} `, el("span", { class: "pill", text: s.status }), " ");
    const url = safeUrl(s.url);
    if (url) info.append(el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: "Open in Jira" }));
  } catch (e) { setNote($("story-info"), e.message, "err"); }
}

$("start").addEventListener("click", async () => {
  $("start").disabled = true;
  setNote($("start-note"), "");
  try {
    const run = await api("/api/runs", { method: "POST", body: { issue_key: keyInput.value.trim() } });
    await refreshRuns();
    openRun(run);
  } catch (e) { setNote($("start-note"), e.message, "err"); }
  syncStart();
});

/* ---------- Pick from a board: 1. board, 2. story ---------- */
let board = null; // { id, name }
let issuesNext = null;
let boardsLoaded = false;
let boardSeq = 0;
let issueSeq = 0;

$("boards").addEventListener("toggle", () => {
  if ($("boards").open && !boardsLoaded) loadBoards();
});
$("board-search").addEventListener("input", debounce(loadBoards, 300));
$("story-search").addEventListener("input", debounce(() => loadIssues(0), 300));
$("board-more").addEventListener("click", () => issuesNext !== null && loadIssues(issuesNext));
$("board-change").addEventListener("click", changeBoard);

async function loadBoards() {
  const seq = ++boardSeq; // a newer search supersedes this one
  const note = $("board-note");
  setNote(note, "Loading boards...");
  try {
    const q = new URLSearchParams({ name: $("board-search").value.trim() });
    const data = await api(`/api/jira/boards?${q}`);
    if (seq !== boardSeq) return;
    boardsLoaded = true;
    $("board-list").replaceChildren(
      ...data.boards.map((b) => {
        const detail = [b.type, b.project].filter(Boolean).join(" \u00b7 ");
        return el("button", { type: "button", class: "pick-item", onclick: () => chooseBoard(b) },
          el("div", { class: "pick-title", text: b.name }),
          detail ? el("div", { class: "pick-sub", text: detail }) : null);
      })
    );
    setNote(note, !data.boards.length ? "No boards match." : data.next !== null ? "More boards match. Type to narrow the list." : "");
  } catch (e) { if (seq === boardSeq) setNote(note, e.message, "err"); }
}

function chooseBoard(b) {
  board = b;
  $("board-step").hidden = true;
  $("board-chosen").hidden = false;
  $("board-chosen-name").textContent = b.name;
  $("story-step").hidden = false;
  $("story-search").value = "";
  $("story-search").parentElement.querySelector(".clear-btn").hidden = true;
  $("board-issues").replaceChildren();
  loadIssues(0);
  $("story-search").focus();
}

function changeBoard() {
  board = null;
  issuesNext = null;
  issueSeq++; // drop any in-flight story request
  $("board-chosen").hidden = true;
  $("story-step").hidden = true;
  $("board-more").hidden = true;
  $("board-issues").replaceChildren();
  $("board-step").hidden = false;
  setNote($("board-note"), "");
  $("board-search").focus();
}

async function loadIssues(startAt) {
  if (!board) return;
  const seq = ++issueSeq;
  const note = $("board-note");
  const term = $("story-search").value.trim();
  setNote(note, startAt ? "Loading more..." : "Loading stories...");
  try {
    const q = new URLSearchParams({ start_at: String(startAt), q: term });
    const data = await api(`/api/jira/boards/${board.id}/issues?${q}`);
    if (seq !== issueSeq) return;
    const list = $("board-issues");
    if (!startAt) list.replaceChildren();
    data.issues.forEach((i) => list.append(issueItem(i)));
    issuesNext = data.next;
    $("board-more").hidden = issuesNext === null;
    markSelectedIssue();
    setNote(note, list.childElementCount ? "" : term ? "No stories on this board match your search." : "No stories on this board.");
  } catch (e) { if (seq === issueSeq) setNote(note, e.message, "err"); }
}

function issueItem(i) {
  const sub = [i.status, i.type, i.assignee].filter(Boolean).join(" \u00b7 ");
  const item = el("button", { type: "button", class: "pick-item", onclick: () => pickIssue(i.key) },
    el("div", { class: "pick-main" }, el("span", { class: "pick-key", text: i.key }), el("span", { class: "pick-title", text: i.summary })),
    sub ? el("div", { class: "pick-sub", text: sub }) : null);
  item.dataset.key = i.key;
  return item;
}

function pickIssue(key) {
  keyInput.value = key;
  keyInput.dispatchEvent(new Event("input"));
  $("boards").open = false; // the choice now lives in the key field; reopening keeps the board and search
  lookupStory();
}

function markSelectedIssue() {
  const current = keyInput.value.trim().toUpperCase();
  document.querySelectorAll("#board-issues .pick-item").forEach((n) => n.classList.toggle("selected", n.dataset.key === current));
}

/* ---------- Runs list ---------- */
let current = null;

async function refreshRuns() {
  try {
    const runs = await api("/api/runs");
    const list = $("run-list");
    list.replaceChildren(
      ...runs.map((r) =>
        el("li", {}, el("button", {
          type: "button", class: current?.id === r.id ? "active" : "",
          onclick: () => openRun(r),
        }, el("span", { text: r.issue_key }), el("span", { class: `badge ${r.status}`, text: r.status })))
      )
    );
    $("clear-runs").disabled = runs.length === 0;
    $("run-list-empty").hidden = runs.length > 0;
  } catch { /* transient; next poll retries */ }
}

$("clear-runs").addEventListener("click", async () => {
  if (!confirm("Clear all saved run history?")) return;
  try {
    await api("/api/runs", { method: "DELETE" });
    current?.source?.close();
    current = null;
    $("run-view").hidden = true;
    $("run-empty").hidden = false;
    await refreshRuns();
  } catch (e) { alert(e.message); }
});

setInterval(() => { if (!$("tab-run").hidden) refreshRuns(); }, 5000);

/* ---------- Run view ---------- */
function setRunStatus(status) {
  const b = $("run-status");
  b.textContent = status;
  b.className = `badge ${status}`;
  $("cancel").hidden = status !== "running";
}

function openRun(run) {
  if (current?.source) current.source.close();
  current = { id: run.id, steps: new Map(), links: new Set(), attention: [], source: null };
  $("run-empty").hidden = true;
  $("run-view").hidden = false;
  $("run-title").textContent = run.issue_key;
  $("run-llm").textContent = "";
  $("attention").replaceChildren();
  $("links").replaceChildren();
  $("steps").replaceChildren();
  $("summary").replaceChildren();
  setRunStatus(run.status);

  const src = new EventSource(`/api/runs/${encodeURIComponent(run.id)}/events`);
  current.source = src;
  src.onmessage = (m) => handleEvent(JSON.parse(m.data));
  src.addEventListener("end", () => { src.close(); refreshRuns(); });
  refreshRuns();
}

$("cancel").addEventListener("click", async () => {
  if (!current) return;
  $("cancel").disabled = true;
  try { await api(`/api/runs/${encodeURIComponent(current.id)}/cancel`, { method: "POST" }); } catch (e) { alert(e.message); }
  $("cancel").disabled = false;
});

const SYMBOL = { success: "\u2713", error: "\u2715", warning: "!", cancelled: "\u25A0" };

function handleEvent(e) {
  switch (e.type) {
    case "run_started":
      $("run-llm").textContent = `Model: ${e.llm}`;
      setRunStatus("running");
      break;
    case "step_started": addStep(e); break;
    case "step_finished": finishStep(e); break;
    case "log": addLog(e); break;
    case "link": addLink(e.label, e.url); break;
    case "awaiting_human": addAttention(e); break;
    case "run_finished": finishRun(e); break;
  }
}

function addStep(e) {
  const icon = el("span", { class: "icon" }, el("span", { class: "spinner" }));
  const meta = el("span", { class: "step-meta", text: fmtTime(e.ts) });
  const msg = el("div", { class: "step-msg", hidden: "" });
  const log = el("div", { class: "step-log", hidden: "" });
  const li = el("li", { class: "step running" },
    el("div", { class: "step-head" }, icon, el("span", { class: "step-title", text: `${e.step}. ${humanize(e.action)}` }), meta),
    e.reason ? el("div", { class: "step-reason", text: e.reason }) : null, msg, log);
  $("steps").append(li);
  current.steps.set(e.step, { li, icon, meta, msg, log, start: e.ts });
  li.scrollIntoView({ block: "nearest" });
}

function finishStep(e) {
  const s = current.steps.get(e.step);
  if (!s) return;
  s.li.className = `step ${e.status}`;
  s.icon.className = `icon ${e.status}`;
  s.icon.textContent = SYMBOL[e.status] || "";
  s.meta.textContent = `${fmtTime(s.start)} \u00b7 ${(e.ts - s.start).toFixed(1)}s`;
  s.msg.className = `step-msg ${e.status}`;
  s.msg.textContent = e.message || "";
  s.msg.hidden = !e.message;
  current.attention.filter((a) => a.step === e.step).forEach((a) => a.node.classList.add("resolved"));
}

function addLog(e) {
  const s = current.steps.get(e.step);
  if (!s) return;
  s.log.hidden = false;
  s.log.append(el("div", { text: `${fmtTime(e.ts)}  ${e.message}` }));
  while (s.log.childElementCount > 200) s.log.firstChild.remove();
  s.log.scrollTop = s.log.scrollHeight;
}

function addLink(label, url) {
  const href = safeUrl(url);
  if (!href || current.links.has(href)) return;
  current.links.add(href);
  $("links").append(el("a", { href, target: "_blank", rel: "noopener noreferrer", text: label }));
}

function addAttention(e) {
  const href = safeUrl(e.url);
  const node = el("div", { class: "attention" },
    el("span", { text: e.message }),
    href ? el("a", { href, target: "_blank", rel: "noopener noreferrer", text: "Open" }) : null);
  $("attention").append(node);
  current.attention.push({ step: e.step, node });
  if (href) addLink(e.kind === "pr_review" ? "Pull request" : "Pipeline run", href);
}

function finishRun(e) {
  setRunStatus(e.status);
  const box = $("summary");
  box.replaceChildren(el("div", { class: `note ${e.status === "success" ? "ok" : e.status === "failed" ? "err" : e.status === "warning" ? "warn" : ""}`, text: e.message }));
  if (e.timeline?.length) box.append(el("ul", {}, ...e.timeline.map((t) => el("li", { text: t }))));
  current.attention.forEach((a) => a.node.classList.add("resolved"));
}

/* ---------- Settings ---------- */
const SECTIONS = [
  { id: "llm", title: "Language model", test: "llm", providerKey: "LLM_PROVIDER" },
  { id: "jira", title: "Jira", test: "jira" },
  { id: "devops", title: "Source control and pipeline", test: "devops", providerKey: "DEVOPS_PROVIDER", azure: true },
];
const MODEL_FIELDS = {
  databricks: "DATABRICKS_MODEL_ENDPOINT",
  azure_openai: "AZURE_OPENAI_DEPLOYMENT",
  openai: "OPENAI_MODEL",
  anthropic: "ANTHROPIC_MODEL",
  gemini: "GEMINI_MODEL",
  openrouter: "OPENROUTER_MODEL",
  ollama: "OLLAMA_MODEL",
  openai_compatible: "LLM_MODEL",
};
const AUTO_MODEL_PROVIDERS = ["databricks", "azure_openai", "openai", "anthropic", "gemini", "openrouter", "openai_compatible"];
let fieldState = new Map();
let clearSet = new Set();
let activeLlmProvider = "auto";
const testResults = {};

async function loadSettings() {
  try { renderSettings(await api("/api/settings")); }
  catch (e) { setNote($("storage-note"), e.message, "err"); }
}

function sourcePill(f) {
  if (f.secret) {
    if (clearSet.has(f.key)) return el("span", { class: "pill", text: "Will be removed on save" });
    if (f.configured && f.source === "ui") return el("span", { class: "pill ok", text: "Saved securely" });
    if (f.configured) return el("span", { class: "pill", text: "From environment (.env)" });
    return el("span", { class: "pill", text: "Not set" });
  }
  return f.source === "env" ? el("span", { class: "pill", text: "From environment (.env)" }) : null;
}

function secretPlaceholder(f) {
  if (!f.configured) return "Not set";
  if (f.source === "env") return "Set in the environment (type here to override)";
  return f.hint ? `Saved \u2022\u2022\u2022\u2022${f.hint} (leave blank to keep)` : "Saved (leave blank to keep)";
}

function buildField(f, view) {
  const id = `f-${f.key}`;
  const row = el("div", { class: "field" });
  const label = el("label", { for: id, text: f.label });
  const star = f.required_for.length ? el("span", { class: "req", title: "Required", text: " *" }) : null;
  if (star) label.append(star);
  const pill = sourcePill(f);
  if (pill) label.append(pill);
  row.append(label);

  let input;
  let control;
  if (f.kind === "select") {
    input = el("select", { id }, ...view.select_options[f.key].map((o) => el("option", { value: o.value, text: o.label })));
    input.value = f.value || "auto";
    control = input;
  } else {
    input = f.secret
      ? el("input", { id, type: "password", autocomplete: "new-password", spellcheck: "false", placeholder: secretPlaceholder(f) })
      : el("input", { id, type: "text", value: f.value || "", placeholder: f.placeholder || "", autocomplete: "off", spellcheck: "false" });
    control = el("div", { class: "input-wrap" }, input,
      el("button", { type: "button", class: "clear-btn", "aria-label": `Clear ${f.label}`, text: "\u00d7" }));
    attachClear(control);
  }
  const inputRow = el("div", { class: f.secret ? "secret-row" : "" }, control);
  if (f.secret && f.configured && f.source === "ui") {
    // A required secret cannot be left empty, so it can only be replaced; optional ones can be removed.
    inputRow.append(f.required_for.length
      ? el("button", {
          type: "button", class: "secondary", text: "Update",
          onclick: () => { input.placeholder = "Type the new value (leave blank to keep the saved one)"; input.focus(); },
        })
      : el("button", {
          type: "button", class: "secondary", text: "Remove",
          onclick: () => { clearSet.add(f.key); input.value = ""; input.dispatchEvent(new Event("input")); input.placeholder = "Will be removed on save"; },
        }));
  }
  row.append(inputRow);
  if (f.help) row.append(el("div", { class: "field-help", text: f.help }));
  row.append(el("div", { class: "field-error", hidden: "" }));
  if (f.kind === "select") input.addEventListener("change", () => {
    delete testResults[f.section];
    const result = $(`result-${f.section}`);
    if (result) { result.textContent = ""; result.className = "result"; }
    applyProviderVisibility();
  });
  fieldState.set(f.key, { f, input, row, star, initial: f.secret ? "" : (f.kind === "select" ? (f.value || (f.key === "LLM_PROVIDER" ? "auto" : "")) : (f.value || "")) });
  input.addEventListener("input", updateModelDiscoveryAvailability);
  return row;
}

function applyProviderVisibility() {
  const selectedLlmProvider = fieldState.get("LLM_PROVIDER")?.input.value || "auto";
  if (activeLlmProvider !== selectedLlmProvider) {
    for (const state of fieldState.values()) {
      if (state.f.section === "llm" && state.f.secret && state.f.providers.includes(activeLlmProvider) && state.input.value) {
        state.input.value = "";
        state.input.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    activeLlmProvider = selectedLlmProvider;
  }
  for (const sec of SECTIONS) {
    const provider = sec.providerKey ? fieldState.get(sec.providerKey)?.input.value : "*";
    for (const { f, row, star } of fieldState.values()) {
      if (f.section !== sec.id) continue;
      // A required field only shows its marker while its provider is the selected one.
      if (star) star.hidden = !(f.required_for.includes("*") || f.required_for.includes(provider));
      if (!sec.providerKey || f.key === sec.providerKey) continue;
      row.hidden = f.providers.length ? !f.providers.includes(provider) : provider === "none";
    }
    if (sec.id === "llm") {
      const hint = $("provider-hint");
      if (hint) hint.hidden = provider !== "auto";
    } else if (sec.azure) {
      const box = $("azure-section");
      if (box) box.hidden = provider !== "azure_devops";
    }
  }
  updateModelDiscoveryAvailability();
  const picker = $("available-models");
  if (picker) {
    picker.replaceChildren(el("option", { value: "", text: "Load models to choose..." }));
    picker.disabled = true;
  }
  const modelNote = $("model-discovery-note");
  if (modelNote) setNote(modelNote, "Save provider credentials, then load the models available to that account.");
}

function modelProviderConfigured(provider) {
  if (!provider || provider === "none") return false;
  if (provider === "ollama") return true;
  const candidates = provider === "auto" ? AUTO_MODEL_PROVIDERS : [provider];
  return candidates.some((candidate) => {
    const required = [...fieldState.values()].filter(
      (state) => state.f.section === "llm" && state.f.required_for.includes(candidate)
    );
    return required.length > 0 && required.every((state) => {
      if (clearSet.has(state.f.key)) return false;
      return state.f.secret
        ? state.f.configured || Boolean(state.input.value.trim())
        : Boolean(state.input.value.trim());
    });
  });
}

function updateModelDiscoveryAvailability() {
  const button = $("load-models");
  if (button) button.disabled = !modelProviderConfigured(fieldState.get("LLM_PROVIDER")?.input.value);
}

function modelDiscoveryBox() {
  return el("div", { class: "model-discovery" },
    el("button", {
      id: "load-models", type: "button", class: "secondary", text: "Save settings and load models",
      onclick: loadAvailableModels,
    }),
    el("select", {
      id: "available-models", disabled: "", "aria-label": "Available models",
      onchange: () => {
        const picker = $("available-models");
        const target = fieldState.get(picker.dataset.field);
        if (target && picker.value) {
          target.input.value = picker.value;
          target.input.dispatchEvent(new Event("input", { bubbles: true }));
        }
      },
    }, el("option", { value: "", text: "Load models to choose..." })),
    el("div", { id: "model-discovery-note", class: "field-help", text: "Save provider credentials, then load the models available to that account." }));
}

async function loadAvailableModels() {
  const button = $("load-models");
  button.disabled = true;
  setNote($("model-discovery-note"), "Saving settings and loading models...");
  try {
    if (!(await saveSettings("llm"))) {
      setNote($("model-discovery-note"), "Settings were not saved. Fix the highlighted fields, then try again.", "err");
      return;
    }
    const result = await api("/api/llm/models", { method: "POST" });
    const picker = $("available-models");
    const target = fieldState.get(result.field);
    if (!target) throw new Error("The model field for this provider is unavailable.");
    const options = [el("option", { value: "", text: "Select a model..." })];
    options.push(...result.models.map((model) => el("option", {
      value: model.id,
      text: model.label === model.id ? model.id : `${model.label} (${model.id})`,
    })));
    const current = target.input.value.trim();
    if (current && !result.models.some((model) => model.id === current)) {
      options.push(el("option", { value: current, text: `Current: ${current}` }));
    }
    picker.replaceChildren(...options);
    picker.dataset.field = result.field;
    picker.value = current;
    picker.disabled = result.models.length === 0;
    setNote($("model-discovery-note"), result.message, result.models.length ? "ok" : "warn");
  } catch (e) {
    setNote($("model-discovery-note"), `${e.message} You can enter the model name manually below.`, "err");
  } finally {
    const activeButton = $("load-models");
    if (activeButton) activeButton.disabled = false;
  }
}

function renderSettings(view) {
  fieldState = new Map();
  clearSet = new Set();
  activeLlmProvider = view.fields.find((f) => f.key === "LLM_PROVIDER")?.value || "auto";
  const { available, backend } = view.secure_storage;
  setNote($("storage-note"),
    available ? "Secrets are kept in your operating system's credential store and are never shown again after saving."
              : `No secure credential store found (${backend}). Saving secrets is disabled; use environment variables or a .env file.`,
    available ? "" : "err");
  const dot = view.dotenv || {};
  setNote($("dotenv-note"),
    !dot.present ? ""
      : dot.used ? "A .env file in the project folder is in use as the default for anything not saved here."
                 : "A .env file exists in the project folder but is ignored here, so nothing from it is used. Settings you enter on this page stay on this machine.");

  const form = $("settings-form");
  form.replaceChildren();
  for (const sec of SECTIONS) {
    const card = el("div", { class: "card settings-card settings-grid" }, el("h2", { text: sec.title }));
    if (sec.id === "llm") card.append(el("div", { id: "provider-hint", class: "note", hidden: "", text: "Auto-detect uses the first provider that has credentials. Pick a provider to edit its credentials here." }));
    const sectionFields = view.fields.filter((f) => f.section === sec.id);
    if (sec.id === "llm") {
      const modelFields = new Set(["LLM_MODEL", ...Object.values(MODEL_FIELDS)]);
      sectionFields.filter((f) => !modelFields.has(f.key)).forEach((f) => card.append(buildField(f, view)));
      card.append(modelDiscoveryBox());
      sectionFields.filter((f) => modelFields.has(f.key)).forEach((f) => card.append(buildField(f, view)));
    } else {
      sectionFields.forEach((f) => card.append(buildField(f, view)));
    }
    if (sec.azure) card.append(el("div", { id: "azure-section" },
      el("div", { class: "note", text: "Azure DevOps and git use your Azure sign-in; no token is stored." }), azureBox()));
    const result = el("span", { class: "result", id: `result-${sec.id}` });
    const actions = el("div", { class: "actions" },
      el("button", { type: "button", class: "primary", text: "Save", onclick: () => saveSettings(sec.id) }));
    if (sec.test) actions.append(el("button", { type: "button", class: "secondary", text: "Save and test", onclick: () => testSection(sec) }));
    actions.append(result);
    card.append(actions);
    form.append(card);
    if (testResults[sec.id]) showResult(sec.id, testResults[sec.id].text, testResults[sec.id].kind);
  }
  applyProviderVisibility();
  refreshAzure();
}

/* ---------- Azure sign-in (az login) ---------- */
let azureTimer = null;

function azureBox() {
  return el("div", { class: "azure-box" },
    el("div", { class: "row" },
      el("span", { id: "azure-status", class: "azure-status", text: "Checking Azure sign-in..." }),
      el("button", { id: "azure-login", type: "button", class: "secondary", text: "Sign in to Azure", onclick: azureLogin }),
      el("button", { id: "azure-cancel", type: "button", class: "secondary", text: "Cancel sign-in", hidden: "", onclick: azureCancel }),
      el("button", { type: "button", class: "link-button", text: "Check again", onclick: refreshAzure })),
    el("div", { id: "azure-help", class: "note" }));
}

async function refreshAzure() {
  const label = $("azure-status");
  if (!label) return;
  clearTimeout(azureTimer);
  try {
    const s = await api("/api/azure/status");
    const btn = $("azure-login");
    const help = $("azure-help");
    if (!label.isConnected) return; // the card was re-rendered while waiting
    btn.disabled = !s.installed || s.login_running;
    $("azure-cancel").hidden = !s.login_running;
    btn.textContent = s.signed_in ? "Switch account" : "Sign in to Azure";
    if (!s.installed) {
      label.textContent = "Azure CLI not found";
      label.className = "azure-status err";
      setNote(help, s.hint, "err");
    } else if (s.login_running) {
      label.textContent = "Waiting for you to finish signing in...";
      label.className = "azure-status warn";
      setNote(help, s.login_hint || "A browser window should have opened on this computer.");
    } else if (s.signed_in) {
      label.textContent = `Signed in as ${s.user}`;
      label.className = "azure-status ok";
      setNote(help, "");
    } else {
      label.textContent = "Not signed in to Azure";
      label.className = "azure-status warn";
      setNote(help, "Click Sign in to Azure; a browser window opens on this computer.");
    }
    if (s.login_running) azureTimer = setTimeout(refreshAzure, 2000);
    else refreshReadiness();
  } catch (e) {
    label.textContent = "Could not check Azure sign-in";
    label.className = "azure-status err";
    setNote($("azure-help"), e.message, "err");
  }
}

async function azureLogin() {
  try { await api("/api/azure/login", { method: "POST" }); }
  catch (e) { setNote($("azure-help"), e.message, "err"); return; }
  refreshAzure();
}

async function azureCancel() {
  try { await api("/api/azure/login/cancel", { method: "POST" }); }
  catch (e) { setNote($("azure-help"), e.message, "err"); return; }
  refreshAzure();
}

function showResult(section, text, kind) {
  const node = $(`result-${section}`);
  if (node) { node.textContent = text; node.className = `result ${kind}`; }
  testResults[section] = { text, kind };
}

async function saveSettings(section) {
  document.querySelectorAll(".field-error").forEach((n) => { n.hidden = true; });
  const values = {};
  for (const [key, s] of fieldState) {
    if (s.f.section !== section) continue; // each Save only touches its own section
    const v = s.input.value;
    if (s.f.secret) { if (v) values[key] = v; }
    else if (v.trim() !== s.initial) values[key] = v.trim();
  }
  const clear = [...clearSet].filter((k) => fieldState.get(k)?.f.section === section);
  try {
    const view = await api("/api/settings", { method: "PUT", body: { values, clear, section } });
    delete testResults[section];
    renderSettings(view);
    showResult(section, "Saved.", "ok");
    refreshReadiness();
    return true;
  } catch (e) {
    if (e.status === 422 || e.errors) {
      for (const state of fieldState.values()) {
        if (state.f.section === section && state.f.secret && state.input.value) {
          state.input.value = "";
          state.input.dispatchEvent(new Event("input", { bubbles: true }));
        }
      }
    }
    if (e.errors) {
      for (const [key, msg] of Object.entries(e.errors)) {
        const s = fieldState.get(key);
        const box = s?.row.querySelector(".field-error");
        if (box) { box.textContent = msg; box.hidden = false; }
      }
    }
    showResult(section, e.errors ? "Not saved. Fill in the fields marked with * (see the messages below the fields)." : e.message, "err");
    return false;
  }
}

async function testSection(sec) {
  if (!(await saveSettings(sec.id))) return;
  showResult(sec.id, "Testing...", "");
  try {
    const r = await api(`/api/settings/test/${sec.test}`, { method: "POST" });
    showResult(sec.id, r.message, "ok");
  } catch (e) { showResult(sec.id, e.message, "err"); }
}

refreshRuns();
showTab(tabFromHash());
