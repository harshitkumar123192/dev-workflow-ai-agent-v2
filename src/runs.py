from __future__ import annotations

import re
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from engine import Workflow
from settings_store import SettingsStore

MAX_ACTIVE_RUNS = 3
MAX_RETAINED_RUNS = 25
MAX_EVENTS_PER_RUN = 3000
_LOG = logging.getLogger(__name__)

_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/@\s]+@")


class Redactor:
    """Removes secrets from anything that will be shown in the UI or stored in run history."""

    def __init__(self, secrets: list[str]) -> None:
        self._secrets = secrets

    def text(self, value: str) -> str:
        for s in self._secrets:
            value = value.replace(s, "***")
        value = _BEARER.sub("Bearer ***", value)
        return _URL_CREDENTIALS.sub("***@", value)

    def any(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self.any(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.any(v) for v in value]
        return value


class RunHistory:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    issue_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    event_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (run_id, event_id)
                );
                """
            )
        if os.name != "nt":
            os.chmod(self.path, 0o600)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def create(self, run: Run) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT INTO runs (id, issue_key, status, started_at) VALUES (?, ?, ?, ?)",
                (run.id, run.issue_key, run.status, run.started_at),
            )

    def add_event(self, run_id: str, event: dict) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                "INSERT INTO events (run_id, event_id, payload) VALUES (?, ?, ?)",
                (run_id, event["id"], json.dumps(event, ensure_ascii=False)),
            )

    def set_status(self, run_id: str, status: str) -> None:
        with self._lock, self._connection() as conn:
            conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))

    def recover_interrupted(self) -> None:
        with self._lock, self._connection() as conn:
            active = conn.execute("SELECT id FROM runs WHERE status = 'running'").fetchall()
            for row in active:
                run_id = row["id"]
                count = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE run_id = ?", (run_id,)
                ).fetchone()[0]
                if count < MAX_EVENTS_PER_RUN:
                    event = {
                        "type": "run_finished", "status": "interrupted",
                        "message": "The app restarted before this run finished.", "timeline": [],
                        "id": count, "ts": time.time(),
                    }
                    conn.execute(
                        "INSERT INTO events (run_id, event_id, payload) VALUES (?, ?, ?)",
                        (run_id, count, json.dumps(event)),
                    )
                conn.execute("UPDATE runs SET status = 'interrupted' WHERE id = ?", (run_id,))

    def load_recent(self, limit: int) -> list[Run]:
        with self._lock, self._connection() as conn:
            rows = conn.execute(
                "SELECT id, issue_key, status, started_at FROM runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            restored = []
            for row in rows:
                events = [
                    json.loads(event["payload"])
                    for event in conn.execute(
                        "SELECT payload FROM events WHERE run_id = ? ORDER BY event_id", (row["id"],)
                    ).fetchall()
                ]
                restored.append(Run(
                    row["issue_key"], run_id=row["id"], status=row["status"],
                    started_at=row["started_at"], events=events,
                ))
            return restored

    def delete(self, run_id: str) -> None:
        with self._lock, self._connection() as conn:
            conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def clear(self) -> None:
        with self._lock, self._connection() as conn:
            conn.execute("DELETE FROM runs")


class Run:
    def __init__(
        self, issue_key: str, *, run_id: Optional[str] = None, status: str = "running",
        started_at: Optional[float] = None, events: Optional[list[dict]] = None,
    ) -> None:
        self.id = run_id or uuid.uuid4().hex[:12]
        self.issue_key = issue_key
        self.status = status
        self.started_at = started_at if started_at is not None else time.time()
        self.events = events or []
        self.cancel = threading.Event()
        self._lock = threading.Lock()

    @property
    def finished(self) -> bool:
        return self.status != "running"

    def add(self, event: dict) -> Optional[dict]:
        with self._lock:
            if len(self.events) < MAX_EVENTS_PER_RUN:
                saved = {**event, "id": len(self.events), "ts": time.time()}
                self.events.append(saved)
                return saved
        return None

    def since(self, index: int) -> list[dict]:
        with self._lock:
            return self.events[index:]

    def summary(self) -> dict:
        return {
            "id": self.id, "issue_key": self.issue_key, "status": self.status,
            "started_at": self.started_at, "events": len(self.events),
        }


class RunManager:
    def __init__(self, store: SettingsStore) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._history = RunHistory(store.data_dir / "run_history.sqlite3")
        self._history.recover_interrupted()
        self._runs = {run.id: run for run in self._history.load_recent(MAX_RETAINED_RUNS)}

    def _trim_locked(self) -> None:
        excess = len(self._runs) - MAX_RETAINED_RUNS
        if excess <= 0:
            return
        finished = sorted(
            (run for run in self._runs.values() if run.finished), key=lambda run: run.started_at
        )
        for old in finished[:excess]:
            del self._runs[old.id]
            self._history.delete(old.id)

    def start(self, issue_key: str) -> Run:
        with self._lock:
            if sum(1 for r in self._runs.values() if not r.finished) >= MAX_ACTIVE_RUNS:
                raise RuntimeError(f"Too many runs in progress (max {MAX_ACTIVE_RUNS}). Cancel or wait for one to finish.")
            run = Run(issue_key)
            self._history.create(run)
            self._runs[run.id] = run
            self._trim_locked()

        env = self._store.effective_env()
        redactor = Redactor(self._store.secret_values(env))

        def emit(event: dict) -> None:
            saved = run.add(redactor.any(event))
            if saved is not None:
                try:
                    self._history.add_event(run.id, saved)
                except sqlite3.Error:
                    _LOG.exception("Could not persist an event for run %s", run.id)

        def work() -> None:
            try:
                run.status = Workflow(env, issue_key, emit, run.cancel).run()
            except Exception as e:  # last-resort guard so the UI never shows a run stuck as "running"
                emit({"type": "run_finished", "status": "failed", "message": f"{type(e).__name__}: {e}", "timeline": []})
                run.status = "failed"
            try:
                self._history.set_status(run.id, run.status)
            except sqlite3.Error:
                _LOG.exception("Could not persist the final status for run %s", run.id)
            with self._lock:
                self._trim_locked()

        threading.Thread(target=work, name=f"run-{run.id}", daemon=True).start()
        return run

    def get(self, run_id: str) -> Optional[Run]:
        with self._lock:
            return self._runs.get(run_id)

    def list(self) -> list[Run]:
        with self._lock:
            return sorted(self._runs.values(), key=lambda r: r.started_at, reverse=True)

    def clear_history(self) -> int:
        with self._lock:
            if any(not run.finished for run in self._runs.values()):
                raise RuntimeError("Wait for active runs to finish before clearing history.")
            count = len(self._runs)
            self._history.clear()
            self._runs.clear()
            return count
