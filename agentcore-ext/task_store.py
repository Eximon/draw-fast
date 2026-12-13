"""Crash-safe task store for AgentCore: saves each step so work resumes after a reboot.

Tasks move pending -> running -> done|failed. On startup, anything left in
'running' was interrupted and is returned to 'pending' so it can be retried
from its last completed step.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional


class TaskStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                step INTEGER NOT NULL DEFAULT 0,
                payload TEXT NOT NULL DEFAULT '{}',
                result TEXT,
                updated REAL NOT NULL
            )"""
        )
        self.db.commit()
        self._recover()

    def _recover(self) -> None:
        self.db.execute("UPDATE tasks SET status='pending', updated=? WHERE status='running'", (time.time(),))
        self.db.commit()

    def add(self, title: str, payload: Optional[dict] = None) -> int:
        cur = self.db.execute(
            "INSERT INTO tasks(title, payload, updated) VALUES (?,?,?)",
            (title, json.dumps(payload or {}), time.time()),
        )
        self.db.commit()
        return cur.lastrowid

    def next_pending(self) -> Optional[dict]:
        row = self.db.execute(
            "SELECT id, title, step, payload FROM tasks WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return {"id": row[0], "title": row[1], "step": row[2], "payload": json.loads(row[3])}

    def start(self, task_id: int) -> None:
        self._set(task_id, status="running")

    def checkpoint(self, task_id: int, step: int) -> None:
        self._set(task_id, step=step)

    def finish(self, task_id: int, ok: bool, result: str = "") -> None:
        self._set(task_id, status="done" if ok else "failed", result=result)

    def pause(self, task_id: int) -> None:
        self._set(task_id, status="pending")

    def get(self, task_id: int) -> Optional[dict]:
        row = self.db.execute(
            "SELECT id, title, status, step, result FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        return None if not row else dict(zip(("id", "title", "status", "step", "result"), row))

    def _set(self, task_id: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE tasks SET {cols}, updated=? WHERE id=?", (*fields.values(), time.time(), task_id))
        self.db.commit()

    def close(self) -> None:
        self.db.close()
