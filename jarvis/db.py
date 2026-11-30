"""SQLite persistence. One connection per thread, WAL mode, small helper API."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL,
  state TEXT NOT NULL, workflow TEXT, trusted INTEGER DEFAULT 0, inputs TEXT, result TEXT,
  error TEXT, note TEXT, idem_key TEXT UNIQUE, created_at REAL, updated_at REAL,
  started_at REAL, finished_at REAL);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS tasks_created ON tasks(created_at);
CREATE TABLE IF NOT EXISTS steps(
  task_id TEXT NOT NULL, idx INTEGER NOT NULL, step_id TEXT NOT NULL, tool TEXT NOT NULL,
  spec TEXT NOT NULL, args TEXT, state TEXT NOT NULL, tier INTEGER, attempts INTEGER DEFAULT 0,
  approved_hash TEXT, output TEXT, error TEXT, error_kind TEXT, verified INTEGER, evidence TEXT,
  started_at REAL, finished_at REAL, PRIMARY KEY(task_id, idx));
CREATE TABLE IF NOT EXISTS approvals(
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, step_idx INTEGER NOT NULL, tool TEXT, tier INTEGER,
  summary TEXT, details TEXT, args_hash TEXT, state TEXT NOT NULL, created_at REAL, decided_at REAL);
CREATE INDEX IF NOT EXISTS approvals_state ON approvals(state);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, origin TEXT, task_id TEXT, tool TEXT,
  tier INTEGER, args TEXT, outcome TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS memory(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY AUTOINCREMENT, due REAL, text TEXT, fired INTEGER DEFAULT 0, action TEXT);
CREATE TABLE IF NOT EXISTS journal(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, ts REAL, op TEXT, src TEXT, dst TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, provider TEXT, model TEXT, prompt_tokens INTEGER,
  completion_tokens INTEGER, ms INTEGER, ok INTEGER, error TEXT);
"""


class DB:
    def __init__(self, path: Path | str, schema: str = SCHEMA):
        self.path = str(path)
        self._local = threading.local()
        self._schema = schema
        with self.conn() as c:
            c.executescript(schema)
            if "reminders" in schema:
                try:
                    c.execute("ALTER TABLE reminders ADD COLUMN action TEXT")   # databases made before timed actions
                except sqlite3.OperationalError:
                    pass

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=15000")
            self._local.c = c
        return c

    def run(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn().execute(sql, tuple(params))

    def many(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        self.conn().executemany(sql, rows)

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        return [dict(r) for r in self.run(sql, params).fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        r = self.run(sql, params).fetchone()
        return dict(r) if r else None

    # key/value helpers -------------------------------------------------
    def kv_get(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def kv_set(self, key: str, value: Any) -> None:
        self.run("INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (key, json.dumps(value), time.time()))

    def kv_age(self, key: str) -> float | None:
        r = self.one("SELECT updated_at FROM kv WHERE key=?", (key,))
        return time.time() - r["updated_at"] if r else None

    def close_thread(self) -> None:
        c = getattr(self._local, "c", None)
        if c is not None:
            c.close()
            self._local.c = None


def j(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def unj(text: str | None, default: Any = None) -> Any:
    if text is None:
        return default
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return default
