from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
from pathlib import Path
from typing import Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from integrations import (
    ISSUE_KEY_RE, IntegrationError, JiraClient, azure_login_cancel, azure_login_start, azure_status, check_ado, check_jira,
    check_devops, check_llm, readiness,
)
from model_catalog import ModelCatalogError, list_available_models
from runs import Redactor, RunManager
from settings_store import (
    SecureStorageUnavailable, SettingsError, SettingsStore, SettingsWriteError, default_data_dir,
)

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = Path(__file__).resolve().parent / "web"
HOST = "127.0.0.1"  # local only: this app holds credentials and can push code
PORT = int(os.getenv("AGENT_UI_PORT", "8765"))

# A project folder that was copied or synced from another machine must not bring that machine's keys along,
# so the UI ignores a .env file unless this is set. Real environment variables always apply.
USE_DOTENV = os.getenv("AGENT_USE_DOTENV", "").lower() in ("1", "true", "yes")
DOTENV_PATH = ROOT / ".env"
if USE_DOTENV:
    load_dotenv(DOTENV_PATH)

store = SettingsStore(default_data_dir())
runs = RunManager(store)
CSRF_TOKEN = secrets.token_urlsafe(32)  # regenerated on every server start
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security(request: Request, call_next):
    # Host check blocks DNS-rebinding; Origin + token checks block cross-site requests.
    if request.headers.get("host", "") not in ALLOWED_HOSTS:
        return JSONResponse({"detail": "Forbidden host"}, status_code=403)
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and origin not in ALLOWED_ORIGINS:
            return JSONResponse({"detail": "Forbidden origin"}, status_code=403)
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), CSRF_TOKEN):
            return JSONResponse({"detail": "Missing or invalid CSRF token"}, status_code=403)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(IntegrationError)
async def integration_error(_: Request, exc: IntegrationError):
    redactor = Redactor(store.secret_values(store.effective_env()))
    return JSONResponse({"detail": redactor.text(str(exc))}, status_code=exc.status if 400 <= exc.status < 600 else 502)


@app.exception_handler(SecureStorageUnavailable)
async def storage_error(_: Request, exc: SecureStorageUnavailable):
    return JSONResponse({"detail": str(exc)}, status_code=500)


@app.exception_handler(SettingsWriteError)
async def write_error(_: Request, exc: SettingsWriteError):
    return JSONResponse({"detail": str(exc)}, status_code=500)


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: dict[str, str] = Field(default_factory=dict, max_length=60)
    clear: list[str] = Field(default_factory=list, max_length=60)
    section: Optional[str] = Field(default=None, pattern="^(llm|jira|devops)$")


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_key: str = Field(max_length=40)


def _check_issue_key(key: str) -> str:
    key = key.strip().upper()
    if not ISSUE_KEY_RE.match(key):
        raise HTTPException(400, "Story key must look like ABC-123.")
    return key


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__CSRF_TOKEN__", CSRF_TOKEN)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def _settings_view() -> dict:
    view = store.public_view()
    view["dotenv"] = {"present": DOTENV_PATH.exists(), "used": USE_DOTENV}
    return view


@app.get("/api/settings")
async def get_settings() -> dict:
    return _settings_view()


@app.post("/api/llm/models")
async def get_llm_models() -> dict:
    try:
        return await asyncio.to_thread(list_available_models, store.effective_env())
    except ModelCatalogError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/api/readiness")
async def get_readiness() -> list[dict]:
    return await asyncio.to_thread(readiness, store.effective_env())


@app.get("/api/azure/status")
async def get_azure_status() -> dict:
    return await asyncio.to_thread(azure_status)


@app.post("/api/azure/login")
async def start_azure_login() -> dict:
    return await asyncio.to_thread(azure_login_start)


@app.post("/api/azure/login/cancel")
async def cancel_azure_login() -> dict:
    return await asyncio.to_thread(azure_login_cancel)


@app.put("/api/settings")
async def put_settings(body: SettingsUpdate) -> dict:
    try:
        store.update(body.values, body.clear, body.section)
    except SettingsError as e:
        return JSONResponse({"detail": "Some settings are invalid.", "errors": e.errors}, status_code=422)
    return _settings_view()


@app.post("/api/settings/test/{target}")
async def test_connection(target: str) -> dict:
    checks = {"llm": check_llm, "jira": check_jira, "devops": check_devops, "ado": check_ado}
    if target not in checks:
        raise HTTPException(404, "Unknown test target.")
    message = await asyncio.to_thread(checks[target], store.effective_env())
    return {"ok": True, "message": Redactor(store.secret_values(store.effective_env())).text(message)}


@app.get("/api/jira/story/{key}")
async def jira_story(key: str) -> dict:
    return await asyncio.to_thread(JiraClient(store.effective_env()).story, _check_issue_key(key))


@app.get("/api/jira/boards")
async def jira_boards(start_at: int = 0, name: str = "") -> dict:
    return await asyncio.to_thread(JiraClient(store.effective_env()).boards, max(0, start_at), name[:100])


@app.get("/api/jira/boards/{board_id}/issues")
async def jira_board_issues(board_id: int, start_at: int = 0, q: str = "") -> dict:
    return await asyncio.to_thread(
        JiraClient(store.effective_env()).board_issues, board_id, max(0, start_at), q[:100]
    )


@app.post("/api/runs")
async def start_run(body: RunRequest) -> dict:
    try:
        run = runs.start(_check_issue_key(body.issue_key))
    except RuntimeError as e:
        raise HTTPException(429, str(e)) from None
    return run.summary()


@app.get("/api/runs")
async def list_runs() -> list[dict]:
    return [r.summary() for r in runs.list()]


@app.delete("/api/runs")
async def clear_runs() -> dict:
    try:
        cleared = await asyncio.to_thread(runs.clear_history)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from None
    return {"cleared": cleared}


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict:
    run = runs.get(run_id)
    if not run:
        raise HTTPException(404, "Run not found.")
    run.cancel.set()
    return run.summary()


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str, request: Request, after: Optional[int] = None) -> StreamingResponse:
    run = runs.get(run_id)
    if not run:
        raise HTTPException(404, "Run not found.")
    last_id = request.headers.get("last-event-id")
    index = after if after is not None else (int(last_id) + 1 if last_id and last_id.isdigit() else 0)

    async def stream():
        nonlocal index
        idle = 0
        while True:
            events = run.since(index)
            for e in events:
                yield f"id: {e['id']}\ndata: {json.dumps(e)}\n\n"
                index = e["id"] + 1
            if not events and run.finished:
                yield "event: end\ndata: {}\n\n"
                return
            idle = 0 if events else idle + 1
            if idle % 30 == 29:
                yield ": keep-alive\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


if __name__ == "__main__":
    print(f"DevFlow AI Agent v2.0 UI: http://localhost:{PORT}")
    print(f"Settings folder: {store.data_dir}")
    if DOTENV_PATH.exists() and not USE_DOTENV:
        print("Note: a .env file exists but is ignored by this UI. Set AGENT_USE_DOTENV=1 to use it.")
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
