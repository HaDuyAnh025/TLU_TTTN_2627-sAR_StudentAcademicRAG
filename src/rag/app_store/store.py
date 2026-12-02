"""Lưu trữ ứng dụng bằng SQLite chuẩn (hội thoại, tin nhắn, phản hồi, hàng chờ tải lên). Tạo bảng khi khởi động; xóa hội thoại = soft delete.

Mọi hàm đều nhận session_id khi thao tác trên dữ liệu của sinh viên: hội thoại của session khác coi như không tồn tại (trả None/0).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL, title TEXT NOT NULL, user_ctx_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deleted_at TEXT);
CREATE INDEX IF NOT EXISTS idx_conv_session ON conversations(session_id, deleted_at, updated_at);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), question TEXT NOT NULL, answer TEXT NOT NULL,
  citations_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL, reason TEXT, clarify_json TEXT, retrieval_meta_json TEXT, usage_json TEXT,
  created_at TEXT NOT NULL, replaced_by TEXT);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS feedback (
  id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES messages(id), session_id TEXT NOT NULL, vote TEXT NOT NULL, reason TEXT, note TEXT,
  created_at TEXT NOT NULL, handled INTEGER NOT NULL DEFAULT 0, in_test_set INTEGER NOT NULL DEFAULT 0,
  UNIQUE(message_id, session_id));
CREATE TABLE IF NOT EXISTS upload_queue (
  id TEXT PRIMARY KEY, file_path TEXT, url TEXT, title TEXT NOT NULL, category TEXT NOT NULL, effective_date TEXT, replace_existing INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, step INTEGER, error_message TEXT, created_at TEXT NOT NULL, file_name TEXT, file_size INTEGER);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _j(v) -> str | None:
    return None if v is None else json.dumps(v, ensure_ascii=False)


def _l(s):
    return None if s is None else json.loads(s)


class Store:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)   # một kết nối, mọi thao tác đi qua self._lock
        self.db.row_factory = sqlite3.Row
        with self._lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            if "user_ctx_json" not in {r["name"] for r in self.db.execute("PRAGMA table_info(messages)").fetchall()}:
                self.db.execute("ALTER TABLE messages ADD COLUMN user_ctx_json TEXT")   # DB tạo trước khi có cột này
            self.db.commit()

    # ------------------------------------------------------------------ nội bộ
    def _q(self, sql: str, args=()):
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def _x(self, sql: str, args=()) -> int:
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.rowcount

    # ------------------------------------------------------------------ hội thoại
    def create_conversation(self, session_id: str, title: str, user_ctx: dict | None = None) -> dict:
        cid, t = new_id("conv"), now_iso()
        self._x("INSERT INTO conversations(id,session_id,title,user_ctx_json,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (cid, session_id, title, json.dumps(user_ctx or {}, ensure_ascii=False), t, t))
        return self.get_conversation(cid, session_id)

    def get_conversation(self, cid: str, session_id: str) -> dict | None:
        r = self._q("SELECT * FROM conversations WHERE id=? AND session_id=? AND deleted_at IS NULL", (cid, session_id))
        if not r:
            return None
        r = r[0]
        return {"conversation_id": r["id"], "session_id": r["session_id"], "title": r["title"], "user_ctx": json.loads(r["user_ctx_json"] or "{}"),
                "created_at": r["created_at"], "updated_at": r["updated_at"]}

    def list_conversations(self, session_id: str) -> list[dict]:
        rows = self._q("SELECT id,title,updated_at FROM conversations WHERE session_id=? AND deleted_at IS NULL ORDER BY updated_at DESC, rowid DESC", (session_id,))
        return [{"conversation_id": r["id"], "title": r["title"], "updated_at": r["updated_at"]} for r in rows]

    def set_conversation_ctx(self, cid: str, user_ctx: dict) -> None:
        self._x("UPDATE conversations SET user_ctx_json=?, updated_at=? WHERE id=?", (json.dumps(user_ctx, ensure_ascii=False), now_iso(), cid))

    def touch_conversation(self, cid: str) -> None:
        self._x("UPDATE conversations SET updated_at=? WHERE id=?", (now_iso(), cid))

    def delete_conversation(self, cid: str, session_id: str) -> bool:
        return self._x("UPDATE conversations SET deleted_at=? WHERE id=? AND session_id=? AND deleted_at IS NULL", (now_iso(), cid, session_id)) > 0

    def delete_all_conversations(self, session_id: str) -> int:
        return self._x("UPDATE conversations SET deleted_at=? WHERE session_id=? AND deleted_at IS NULL", (now_iso(), session_id))

    # ------------------------------------------------------------------ tin nhắn
    def add_message(self, cid: str, question: str, answer: str, citations: list, status: str, reason: str | None, clarify: dict | None,
                    retrieval_meta: dict | None, usage: dict | None, user_ctx: dict | None = None) -> dict:
        mid, t = new_id("msg"), now_iso()
        self._x("INSERT INTO messages(id,conversation_id,question,answer,citations_json,status,reason,clarify_json,retrieval_meta_json,usage_json,created_at,user_ctx_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (mid, cid, question, answer, json.dumps(citations, ensure_ascii=False), status, reason, _j(clarify),
                                                     _j(retrieval_meta), _j(usage), t, _j(user_ctx or {})))
        self.touch_conversation(cid)
        return self._msg(self._q("SELECT * FROM messages WHERE id=?", (mid,))[0])

    @staticmethod
    def _msg(r) -> dict:
        return {"message_id": r["id"], "conversation_id": r["conversation_id"], "question": r["question"], "answer": r["answer"],
                "citations": json.loads(r["citations_json"] or "[]"), "status": r["status"], "reason": r["reason"], "clarify": _l(r["clarify_json"]),
                "retrieval_meta": _l(r["retrieval_meta_json"]), "usage": _l(r["usage_json"]), "created_at": r["created_at"], "replaced_by": r["replaced_by"],
                "user_ctx": _l(r["user_ctx_json"]) or {}}

    def list_messages(self, cid: str, include_replaced: bool = False) -> list[dict]:
        sql = "SELECT * FROM messages WHERE conversation_id=?" + ("" if include_replaced else " AND replaced_by IS NULL") + " ORDER BY created_at, rowid"
        return [self._msg(r) for r in self._q(sql, (cid,))]

    def get_message(self, mid: str, session_id: str | None = None) -> dict | None:
        """session_id: chỉ trả khi hội thoại thuộc session đó (None = không kiểm, dùng cho quản trị)."""
        rows = self._q("SELECT m.*, c.session_id AS sid, c.deleted_at AS cdel FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE m.id=?", (mid,))
        if not rows:
            return None
        r = rows[0]
        if session_id is not None and (r["sid"] != session_id or r["cdel"] is not None):
            return None
        d = self._msg(r)
        d["session_id"] = r["sid"]
        return d

    def mark_replaced(self, old_id: str, new_id_: str) -> None:
        self._x("UPDATE messages SET replaced_by=? WHERE id=?", (new_id_, old_id))

    def usd_today(self) -> float:
        """Tổng chi phí LLM (USD) của các tin nhắn tạo trong ngày hiện tại (giờ máy chủ; created_at lưu UTC nên so theo ngày UTC)."""
        day = datetime.now(timezone.utc).date().isoformat()
        tot = 0.0
        for r in self._q("SELECT usage_json FROM messages WHERE created_at >= ?", (day,)):
            u = _l(r["usage_json"]) or {}
            tot += float(u.get("cost_usd") or 0)
        return tot

    # ------------------------------------------------------------------ phản hồi
    def upsert_feedback(self, message_id: str, session_id: str, vote: str, reason: str | None, note: str | None) -> dict:
        with self._lock:
            old = self._q("SELECT id FROM feedback WHERE message_id=? AND session_id=?", (message_id, session_id))
            if old:
                fid = old[0]["id"]
                self._x("UPDATE feedback SET vote=?, reason=?, note=?, created_at=?, handled=0 WHERE id=?", (vote, reason, note, now_iso(), fid))
            else:
                fid = new_id("fb")
                self._x("INSERT INTO feedback(id,message_id,session_id,vote,reason,note,created_at) VALUES(?,?,?,?,?,?,?)",
                        (fid, message_id, session_id, vote, reason, note, now_iso()))
            return self.get_feedback(fid)

    def get_feedback(self, fid: str) -> dict | None:
        r = self._q("SELECT * FROM feedback WHERE id=?", (fid,))
        return self._fb(r[0]) if r else None

    @staticmethod
    def _fb(r) -> dict:
        return {"feedback_id": r["id"], "message_id": r["message_id"], "session_id": r["session_id"], "vote": r["vote"], "reason": r["reason"], "note": r["note"],
                "created_at": r["created_at"], "handled": bool(r["handled"]), "in_test_set": bool(r["in_test_set"])}

    def feedback_for_message(self, message_id: str, session_id: str) -> dict | None:
        r = self._q("SELECT * FROM feedback WHERE message_id=? AND session_id=?", (message_id, session_id))
        return self._fb(r[0]) if r else None

    def list_feedback(self) -> list[dict]:
        return [self._fb(r) for r in self._q("SELECT * FROM feedback ORDER BY created_at DESC, rowid DESC")]

    def update_feedback(self, fid: str, handled: bool | None, in_test_set: bool | None) -> dict | None:
        with self._lock:
            cur = self.get_feedback(fid)
            if not cur:
                return None
            self._x("UPDATE feedback SET handled=?, in_test_set=? WHERE id=?",
                    (int(cur["handled"] if handled is None else handled), int(cur["in_test_set"] if in_test_set is None else in_test_set), fid))
            return self.get_feedback(fid)

    # ------------------------------------------------------------------ hàng chờ tải lên
    def add_upload(self, file_path: str | None, url: str | None, title: str, category: str, effective_date: str | None, replace_existing: bool,
                   file_name: str | None, file_size: int | None, note: str) -> dict:
        uid = new_id("up")
        self._x("INSERT INTO upload_queue(id,file_path,url,title,category,effective_date,replace_existing,status,step,error_message,created_at,file_name,file_size)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (uid, file_path, url, title, category, effective_date, int(replace_existing), "processing", 1, note, now_iso(),
                                                       file_name, file_size))
        return self.get_upload(uid)

    @staticmethod
    def _up(r) -> dict:
        return {k: r[k] for k in r.keys()} | {"replace_existing": bool(r["replace_existing"])}

    def get_upload(self, uid: str) -> dict | None:
        r = self._q("SELECT * FROM upload_queue WHERE id=?", (uid,))
        return self._up(r[0]) if r else None

    def list_uploads(self) -> list[dict]:
        return [self._up(r) for r in self._q("SELECT * FROM upload_queue ORDER BY created_at DESC, rowid DESC")]

    def delete_upload(self, uid: str) -> dict | None:
        with self._lock:
            u = self.get_upload(uid)
            if u:
                self._x("DELETE FROM upload_queue WHERE id=?", (uid,))
            return u


class RateLimiter:
    """Cửa sổ trượt 60 giây theo khóa (session)."""

    def __init__(self, per_minute: int, clock=time.monotonic) -> None:
        self.per_minute, self.clock, self.hits, self._lock = per_minute, clock, {}, threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            q = [t for t in self.hits.get(key, []) if now - t < 60.0]
            ok = len(q) < self.per_minute
            if ok:
                q.append(now)
            self.hits[key] = q
            return ok
