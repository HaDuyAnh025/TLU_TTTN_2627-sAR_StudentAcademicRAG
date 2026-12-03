"""Cache câu trả lời (v2, mục D): SQLite dùng được từ nhiều luồng, TTL. Chỉ lưu khóa BĂM (không lưu câu hỏi) và kết quả trả lời.

Hai loại khóa, cùng gồm user_ctx + sha cấu hình + sha FROZEN (đổi cấu hình hay dữ liệu thì không trúng cache cũ):
- khóa GỐC (raw_key): câu người dùng gõ (NFC, chữ thường, gộp khoảng trắng) + hash history; tra TRƯỚC mọi lần gọi LLM;
- khóa CHUẨN (make_key): câu sau viết lại / chuẩn hóa; bắt được các cách gõ khác nhau của cùng một câu.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path


def make_key(canonical: str, user_ctx: dict | None, config_sha: str, frozen_sha: str) -> str:
    q = " ".join(unicodedata.normalize("NFC", canonical or "").split()).casefold()
    ctx = {k: v for k, v in (user_ctx or {}).items() if v is not None}
    return hashlib.sha256(json.dumps([q, ctx, config_sha, frozen_sha], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def sha_of(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def raw_key(question: str, history: list[str], user_ctx: dict | None, config_sha: str, frozen_sha: str) -> str:
    return make_key(question, user_ctx, f"{config_sha}|goc|{sha_of(list(history))}", frozen_sha)


class AnswerCache:
    def __init__(self, path: str | Path, ttl_days: float = 7, clock=time.time) -> None:
        self.ttl, self.clock = float(ttl_days) * 86400, clock
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        with self._lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.execute("CREATE TABLE IF NOT EXISTS answers(key TEXT PRIMARY KEY, created REAL NOT NULL, result_json TEXT NOT NULL)")
            self.purge()

    def purge(self) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM answers WHERE created < ?", (self.clock() - self.ttl,))

    def get(self, key: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT result_json FROM answers WHERE key=? AND created >= ?", (key, self.clock() - self.ttl)).fetchone()
        return json.loads(row[0]) if row else None

    def created(self, key: str) -> float | None:
        with self._lock:
            row = self.db.execute("SELECT created FROM answers WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put(self, key: str, result: dict, created: float | None = None) -> None:
        """created: giữ tuổi của mục gốc khi chép sang khóa khác (không kéo dài TTL)."""
        with self._lock:
            self.purge()
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO answers(key, created, result_json) VALUES (?,?,?)", (key, self.clock() if created is None else created, json.dumps(result, ensure_ascii=False, default=str)))

    def close(self) -> None:
        with self._lock:
            self.db.close()
