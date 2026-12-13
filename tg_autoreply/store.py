"""Состояние сервиса: ключ → значение со сроком жизни, в одном файле SQLite.

Хранится только служебное: id последних сообщений, пометки скама, паузы, очередь
повтора. Тексты переписки сюда не пишем, кроме очереди повтора (она чистится сама).
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any


class Store:
    def __init__(self, path: str, clock=time.time):
        self.clock = clock
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, exp INTEGER)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "text TEXT NOT NULL, created INTEGER NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events (ts INTEGER NOT NULL, kind TEXT NOT NULL, chat INTEGER)"
        )

    def now(self) -> int:
        return int(self.clock())

    # ---------- ключ → значение ----------

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT v, exp FROM kv WHERE k = ?", (key,)).fetchone()
        if not row:
            return default
        v, exp = row
        if exp is not None and exp <= self.now():
            self.db.execute("DELETE FROM kv WHERE k = ?", (key,))
            return default
        return json.loads(v)

    def put(self, key: str, value: Any, ttl: int | None = None) -> None:
        exp = self.now() + int(ttl) if ttl else None
        self.db.execute(
            "INSERT INTO kv (k, v, exp) VALUES (?, ?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v = excluded.v, exp = excluded.exp",
            (key, json.dumps(value, ensure_ascii=False), exp),
        )

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM kv WHERE k = ?", (key,))

    def keys(self, prefix: str) -> list[str]:
        rows = self.db.execute(
            "SELECT k FROM kv WHERE substr(k, 1, ?) = ? AND (exp IS NULL OR exp > ?) ORDER BY k",
            (len(prefix), prefix, self.now()),
        ).fetchall()
        return [r[0] for r in rows]

    def purge(self) -> None:
        self.db.execute("DELETE FROM kv WHERE exp IS NOT NULL AND exp <= ?", (self.now(),))
        self.db.execute("DELETE FROM events WHERE ts < ?", (self.now() - 8 * 24 * 3600,))
        self.db.execute("DELETE FROM pending WHERE created < ?", (self.now() - 3 * 24 * 3600,))

    # ---------- очередь повтора ----------

    def pending_add(self, text: str, keep: int = 30) -> None:
        self.db.execute("INSERT INTO pending (text, created) VALUES (?, ?)", (text, self.now()))
        self.db.execute(
            "DELETE FROM pending WHERE id NOT IN (SELECT id FROM pending ORDER BY id DESC LIMIT ?)",
            (keep,),
        )

    def pending_all(self) -> list[tuple[int, str]]:
        return self.db.execute("SELECT id, text FROM pending ORDER BY id").fetchall()

    def pending_drop(self, ids: list[int]) -> None:
        self.db.executemany("DELETE FROM pending WHERE id = ?", [(i,) for i in ids])

    def pending_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]

    # ---------- счётчики для лимитов и /status ----------

    def event(self, kind: str, chat: int | None = None) -> None:
        self.db.execute("INSERT INTO events (ts, kind, chat) VALUES (?, ?, ?)", (self.now(), kind, chat))

    def count(self, kind: str, since: int, chat: int | None = None) -> int:
        if chat is None:
            q = "SELECT COUNT(*) FROM events WHERE kind = ? AND ts >= ?"
            return self.db.execute(q, (kind, since)).fetchone()[0]
        q = "SELECT COUNT(*) FROM events WHERE kind = ? AND ts >= ? AND chat = ?"
        return self.db.execute(q, (kind, since, chat)).fetchone()[0]
