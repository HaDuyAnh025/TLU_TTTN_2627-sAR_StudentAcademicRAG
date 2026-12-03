"""Test backend theo hợp đồng SPEC mục 6: chat JSON/SSE, hội thoại, phản hồi, file gốc (PII), quản trị, hạn mức. Pipeline/retriever giả, SQLite trong bộ nhớ."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bcrypt  # noqa: E402
import numpy as np  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import _purge_daily, create_app  # noqa: E402
from app.routes import AppDeps, delta_pieces  # noqa: E402
from rag.app_store import mapping as MP  # noqa: E402
from rag.app_store import privacy as PV  # noqa: E402
from rag.app_store import refusals as RF  # noqa: E402
from rag.app_store import security as SEC  # noqa: E402
from rag.app_store.catalog import Catalog  # noqa: E402
from rag.app_store.security import AdminAuth  # noqa: E402
from rag.app_store.store import RateLimiter, Store  # noqa: E402
from rag.embedding.openai_embedder import EmbeddingCache  # noqa: E402
from rag.retrieval.dense import QueryEmbedder  # noqa: E402
from rag.pipeline import AnswerResult  # noqa: E402
from test_embedding import DIM, FakeClient, make_cfg  # noqa: E402

SECRET = "x" * 40
PW = "mật-khẩu-thử-123"
SID = "sess_aaaaaaaa"
OTHER = "sess_bbbbbbbb"

GROUPS = {"quy_che": {"ten": "Quy chế", "versions": [
    {"doc_id": "qc37", "khoa_tu": None, "khoa_den": 37, "status": "hieu_luc", "label": "khóa 37 trở về trước"},
    {"doc_id": "qc38", "khoa_tu": 38, "khoa_den": 38, "status": "hieu_luc", "label": "khóa 38"},
    {"doc_id": "qc39", "khoa_tu": 39, "khoa_den": 99, "status": "hieu_luc", "label": "khóa 39 trở đi"}]}}

CITED = "Học phí học lại là 650.000 đồng mỗi tín chỉ [1]. Điểm đạt là 4,0 [2].\n\nNguồn:\n[1] A\n[2] B\n[3] C"


def ar(**kw) -> dict:
    base = dict(question="q", answer="x", behavior="answer", reason=None, citations={}, checks={"relevance_gate": {"max_dense_cosine": 0.7, "max_bm25": 30.0}},
                retrieval={"top": [{"chunk_id": "hp::1", "doc_id": "hp", "score": 0.03}], "bac_source": "default"}, usage={"calls": 1, "input_tokens": 100, "output_tokens": 20,
                "cost_usd": 0.001}, timings={"total": 0.1}, prompt_version="v4", prompt_sha256="s", model="m")
    base.update(kw)
    return AnswerResult(**base).to_dict()


def cites():
    return {1: {"doc_id": "hp", "breadcrumb": "QĐ học phí > Điều 3", "page_start": 2, "page_end": 2, "source_url": "https://thanglong.edu.vn/hp", "scope": "khóa 38",
                "excerpt": "e", "chunk_id": "hp::1", "chunk_ids": ["hp::1"], "score": 0.031, "full_text": "Điều 3. " + "Mở đầu. " * 80 + "Học phí học lại là 650.000 đồng mỗi tín chỉ. " + "Kết thúc. " * 80},
            2: {"doc_id": "qc38", "breadcrumb": "Quy chế > Điều 9", "page_start": 5, "page_end": 5, "source_url": None, "scope": "khóa 38", "excerpt": "e2", "chunk_id": "qc::2",
                "score": 0.02, "full_text": "Điểm đạt là 4,0."},
            3: {"doc_id": "hp", "breadcrumb": "x", "page_start": 1, "page_end": 1, "source_url": None, "scope": "", "excerpt": "e3", "chunk_id": "hp::9", "score": 0.01, "full_text": "z"}}


class FakePipeline:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.retriever = SimpleNamespace(retrieve=self._retrieve)

    def answer(self, question, user_ctx=None, config=None, mode=None, on_phase=None):
        self.calls.append((question, user_ctx))
        if self.fail:
            raise self.fail
        for ph in ("retrieving", "generating", "checking"):
            if on_phase:
                on_phase(ph)
        q = question.lower()
        if "tín chỉ tối đa" in q and not (user_ctx or {}).get("khoa"):
            return SimpleNamespace(to_dict=lambda: ar(question=question, answer="Quy định này khác nhau theo từng khóa. Bạn là sinh viên khóa nào? (Có các phiên bản áp dụng cho: a)",
                                                       behavior="ask_clarify", reason="need_khoa",
                                                       followup={"type": "khoa", "options": [], "versions": [{"label": v["label"], "doc_id": v["doc_id"]} for v in GROUPS["quy_che"]["versions"]]}))
        if "thời tiết" in q:
            return SimpleNamespace(to_dict=lambda: ar(question=question, answer="Mình không tìm thấy thông tin này.", behavior="refuse", reason="low_score"))
        return SimpleNamespace(to_dict=lambda: ar(question=question, answer=CITED, citations=cites()))

    def gate_reason(self, res):
        return None if res.max_dense_cosine >= 0.464 else "low_score"

    @staticmethod
    def _retrieve(q, config, mode, ctx):
        rows = [{"rank": 1, "chunk_id": "hp::1", "score": 0.03, "doc_id": "hp", "breadcrumb": "QĐ học phí > Điều 3"},
                {"rank": 2, "chunk_id": "qc::1", "score": 0.02, "doc_id": "qc38", "breadcrumb": "Quy chế > Điều 9"}]
        return SimpleNamespace(candidates={"ranked": rows}, max_dense_cosine=0.7, max_bm25=30.0)


META = {
    "hp": {"file": "hp.pdf", "doc_type": "hoc_phi", "in_scope": True, "title": "Quyết định học phí", "status": "hieu_luc", "issued_date": "2025-09-01",
           "source_url": "https://thanglong.edu.vn/hp", "source_urls": ["https://thanglong.edu.vn/hp"]},
    "qc38": {"file": "qc38.pdf", "doc_type": "quy_che", "in_scope": True, "title": "Quy chế đào tạo", "status": "hieu_luc", "khoa_tu": 38, "khoa_den": 38},
    "pii": {"file": "pii.pdf", "doc_type": "thong_bao", "in_scope": True, "title": "Thông báo khóa luận", "status": "hieu_luc",
            "source_url": "https://thanglong.edu.vn/pii", "source_urls": ["https://thanglong.edu.vn/pii"]},
    "pii_nourl": {"file": "pii2.pdf", "doc_type": "thong_bao", "in_scope": True, "title": "TB 2", "status": "hieu_luc"},
    "oos": {"file": "oos.pdf", "doc_type": "khac", "in_scope": False, "title": "Danh sách", "status": "hieu_luc", "source_url": "https://thanglong.edu.vn/oos"},
    "oos_nourl": {"file": "oos2.pdf", "doc_type": "khac", "in_scope": False, "title": "DS 2", "status": "hieu_luc"},
    "web": {"file": "page.json", "doc_type": "thong_bao", "in_scope": True, "title": "Trang web", "status": "hieu_luc", "source_url": "https://thanglong.edu.vn/web"},
    "evil": {"file": "../secret.txt", "doc_type": "khac", "in_scope": True, "title": "evil", "status": "hieu_luc"},
    "evil2": {"file": "/etc/passwd", "doc_type": "khac", "in_scope": True, "title": "evil2", "status": "hieu_luc"},
    "old": {"file": "old.pdf", "doc_type": "quy_che", "in_scope": True, "title": "Hết hiệu lực", "status": "het_hieu_luc"},
    "bad": {"file": "bad.pdf", "doc_type": "khac", "in_scope": True, "title": "Trạng thái lạ", "status": "khac"},
}


def mk_chunks():
    def ch(cid, doc, page, loc, text, table=False):
        return {"chunk_id": cid, "doc_id": doc, "page": page, "page_end": page, "loc": loc, "tokens": 10, "is_table": table, "text": text}
    return {"hp": [ch("hp::1", "hp", 2, "QĐ học phí > Điều 3", "Học phí học lại là 650.000 đồng."), ch("hp::2", "hp", 3, "Bảng", "A | B", True),
                   *[ch(f"hp::{i}", "hp", 4, "Điều", f"nội dung {i}") for i in range(3, 15)]],
            "qc38": [ch("qc::1", "qc38", 5, "Quy chế > Điều 9", "Điểm đạt là 4,0.")], "pii": [ch("pii::1", "pii", 1, "x", "t")], "pii_nourl": [ch("p2::1", "pii_nourl", 1, "x", "t")],
            "web": [ch("w::1", "web", 1, "x", "t")], "evil": [ch("e::1", "evil", 1, "x", "t")], "evil2": [ch("e2::1", "evil2", 1, "x", "t")], "old": [ch("o::1", "old", 1, "x", "t")],
            "bad": [ch("b::1", "bad", 1, "x", "t")]}


@pytest.fixture
def env(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    for n in ("hp.pdf", "pii.pdf", "pii2.pdf", "oos.pdf", "old.pdf", "bad.pdf"):
        (raw / n).write_bytes(b"%PDF-1.4 " + n.encode())
    (tmp_path / "secret.txt").write_text("BÍ MẬT", encoding="utf-8")
    cat = Catalog(META, mk_chunks(), {"pii", "pii_nourl"}, raw, ("thanglong.edu.vn",), "2026-11-29")
    cfg = {"db_path": "x.db", "uploads_dir": "uploads", "upload_max_mb": 0.001, "upload_exts": ["pdf", "docx", "png", "jpg"], "feedback_candidates": "eval/feedback_candidates.jsonl",
           "cors_origins": ["http://localhost:3000"], "rate_limit": {"per_minute": 5}, "daily_budget_usd": 2.0, "admin": {"jwt_hours": 8}}
    auth = AdminAuth("admin", bcrypt.hashpw(PW.encode(), bcrypt.gensalt(rounds=4)).decode(), SECRET)
    deps = AppDeps(cfg=cfg, store=Store(":memory:"), catalog=cat, auth=auth, groups_fn=lambda: GROUPS, root=tmp_path)
    pipe = FakePipeline()
    client = TestClient(create_app(pipe, health_fn=lambda: {"ok": True}, deps=deps), raise_server_exceptions=False)
    return SimpleNamespace(c=client, pipe=pipe, deps=deps, tmp=tmp_path)


def admin_h(env, **kw):
    r = env.c.post("/api/admin/login", json={"username": "admin", "password": PW})
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def chat(env, q="Học phí học lại?", sid=SID, **kw):
    return env.c.post("/api/chat", json={"session_id": sid, "question": q, **kw})


# ------------------------------------------------------------------------------------------------ chat
def test_chat_json_new_conversation_and_citations_only_cited(env):
    r = chat(env, "Học phí học lại là bao nhiêu? " + "x" * 80)
    assert r.status_code == 200
    m = r.json()
    assert m["status"] == "ok" and m["message_id"].startswith("msg_") and m["conversation_id"].startswith("conv_") and m["related_questions"] == []
    assert [c["n"] for c in m["citations"]] == [1, 2]            # [3] chỉ nằm ở mục Nguồn: không tính
    lst = env.c.get("/api/conversations", params={"session_id": SID}).json()
    assert len(lst) == 1 and len(lst[0]["title"]) <= 60 and lst[0]["conversation_id"] == m["conversation_id"]


def test_citation_fields_and_excerpt_prefers_answer_numbers(env):
    c1 = chat(env).json()["citations"][0]
    assert c1["doc_id"] == "hp" and c1["chunk_id"] == "hp::1" and c1["title"] == "Quyết định học phí" and c1["type"] == "pdf" and c1["file"] == "hp.pdf"
    assert c1["page"] == 2 and c1["loc"] == "QĐ học phí > Điều 3" and c1["rerank_score"] == 0.031 and c1["url"] == "https://thanglong.edu.vn/hp"
    assert "650.000" in c1["excerpt_highlight"] and len(c1["excerpt_highlight"]) <= 500
    assert len(c1.get("excerpt_before", "")) <= 120 and len(c1.get("excerpt_after", "")) <= 120


def test_citations_exactly_the_cited_ks(env):
    # câu trả lời chỉ trích [2]: citations phải là [2] (giữ số k), không kèm [1],[3]
    env.pipe.answer = lambda q, ctx=None, config=None, mode=None, on_phase=None: SimpleNamespace(to_dict=lambda: ar(question=q, answer="Điểm đạt là 4,0 [2].", citations=cites()))
    m = chat(env).json()
    assert [c["n"] for c in m["citations"]] == [2] and m["citations"][0]["doc_id"] == "qc38"


def test_chat_sse_order_and_only_post_check_text(env):
    r = env.c.post("/api/chat", json={"session_id": SID, "question": "Học phí?"}, headers={"Accept": "text/event-stream"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in r.text.strip().split("\n\n"):
        ev = block.split("\n")[0][7:]
        events.append((ev, json.loads(block.split("\n")[1][6:])))
    names = [e for e, _ in events]
    assert names[0] == "status" and names[-1] == "done" and "delta" in names
    assert names.index("delta") > max(i for i, n in enumerate(names) if n == "status")   # mọi status trước delta đầu tiên; delta chỉ phát sau khi pipeline (hậu kiểm) xong
    assert [d["phase"] for e, d in events if e == "status"] == ["retrieving", "generating", "checking"]
    text = "".join(d["text"] for e, d in events if e == "delta")
    done = events[-1][1]
    assert text == done["answer"] == CITED and done["status"] == "ok" and done["citations"][0]["n"] == 1
    saved = env.c.get(f"/api/conversations/{done['conversation_id']}", params={"session_id": SID}).json()
    assert saved["messages"][0]["message_id"] == done["message_id"]


def test_delta_pieces_roundtrip():
    s = "Học phí học lại là 650.000 đồng mỗi tín chỉ [1]. " * 7 + "x" * 80
    p = delta_pieces(s)
    assert "".join(p) == s and all(len(x) <= 80 for x in p) and len(p) > 5


def test_sse_error_event_when_pipeline_fails(env):
    env.pipe.fail = RuntimeError("boom OPENAI_API_KEY=sk-secret")
    r = env.c.post("/api/chat", json={"session_id": SID, "question": "x"}, headers={"Accept": "text/event-stream"})
    assert "event: error" in r.text and "sk-secret" not in r.text and "boom" not in r.text
    r2 = chat(env, "x")
    assert r2.status_code == 500 and r2.json()["code"] == "internal_error" and "sk-secret" not in r2.text and "Traceback" not in r2.text


def test_need_khoa_then_choose_khoa_applies_to_following_questions(env):
    m = chat(env, "Tín chỉ tối đa mỗi học kỳ là bao nhiêu?").json()
    assert m["status"] == "need_khoa" and m["clarify"]["prompt"].endswith("Bạn là sinh viên khóa nào?")
    assert [(o["label"], o["value"], o["khoa_tu"], o["khoa_den"]) for o in m["clarify"]["options"]] == [
        ("Khóa 37 trở về trước", 37, None, 37), ("Khóa 38", 38, 38, 38), ("Khóa 39 trở đi", 39, 39, 99)]
    cid = m["conversation_id"]
    m2 = chat(env, "Tín chỉ tối đa mỗi học kỳ là bao nhiêu?", conversation_id=cid, user_ctx={"khoa": 38}).json()
    assert m2["status"] == "ok" and env.pipe.calls[-1][1] == {"khoa": 38}
    m3 = chat(env, "Học phí học lại?", conversation_id=cid).json()   # không gửi lại khóa: dùng khóa đã lưu
    assert env.pipe.calls[-1][1] == {"khoa": 38} and m3["conversation_id"] == cid
    d = env.c.get(f"/api/conversations/{cid}", params={"session_id": SID}).json()
    assert len(d["messages"]) == 3 and d["messages"][0]["clarify"]["options"][1]["value"] == 38


def test_refuse_maps_to_no_source_with_reason(env):
    m = chat(env, "Thời tiết hôm nay?").json()
    assert m["status"] == "no_source" and m["reason"] == "low_score" and m["citations"] == [] and "clarify" not in m


@pytest.mark.parametrize("raw,mapped", [("no_results", "low_score"), ("personal_info", "personal_info"), ("quote_not_in_context", "quote_not_in_context"),
                                          ("not_in_context", "not_in_context"), ("citation_failed", "not_in_context")])
def test_reason_mapping(raw, mapped):
    f = MP.message_fields(ar(behavior="refuse", reason=raw, answer="Không tìm thấy."), None, {})
    assert f["status"] == "no_source" and f["reason"] == mapped


def test_conversation_of_other_session_is_404(env):
    cid = chat(env).json()["conversation_id"]
    assert env.c.get(f"/api/conversations/{cid}", params={"session_id": OTHER}).status_code == 404
    assert env.c.delete(f"/api/conversations/{cid}", params={"session_id": OTHER}).status_code == 404
    assert chat(env, "tiếp", sid=OTHER, conversation_id=cid).status_code == 404
    assert env.c.get("/api/conversations", params={"session_id": OTHER}).json() == []
    assert env.c.get(f"/api/conversations/{cid}", params={"session_id": SID}).status_code == 200


def test_delete_one_and_delete_all(env):
    a, b = chat(env).json()["conversation_id"], chat(env, "khác").json()["conversation_id"]
    assert env.c.delete(f"/api/conversations/{a}", params={"session_id": SID}).status_code == 200
    assert [c["conversation_id"] for c in env.c.get("/api/conversations", params={"session_id": SID}).json()] == [b]
    assert env.deps.store.db.execute("SELECT COUNT(*) FROM conversations WHERE id=?", (a,)).fetchone()[0] == 0   # xóa hẳn
    assert env.c.get(f"/api/conversations/{a}", params={"session_id": SID}).status_code == 404
    assert env.c.delete("/api/conversations", params={"session_id": SID}).json()["deleted"] == 1
    assert env.c.get("/api/conversations", params={"session_id": SID}).json() == []


def test_validation_errors_are_json_code_message(env):
    r = env.c.post("/api/chat", json={"session_id": "bad id!", "question": "x"})
    assert r.status_code == 422 and set(r.json()) == {"code", "message"} and r.json()["code"] == "invalid_request"
    assert env.c.post("/api/chat", json={"session_id": SID, "question": ""}).status_code == 422
    assert env.c.post("/api/chat", json={"session_id": SID, "question": "x", "user_ctx": {"khoa": 5}}).status_code == 422


# ------------------------------------------------------------------------------------------------ phản hồi
def test_feedback_upsert_and_ownership(env):
    m = chat(env).json()
    f1 = env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "down", "reason": "wrong_info", "note": "sai"}).json()
    assert f1["status"] == "received"
    f2 = env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "up"}).json()
    assert f2["feedback_id"] == f1["feedback_id"]                                       # một message một feedback / session: gửi lại thì cập nhật
    d = env.c.get(f"/api/conversations/{m['conversation_id']}", params={"session_id": SID}).json()
    assert d["messages"][0]["feedback"] == {"vote": "up"}
    assert env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": OTHER, "vote": "up"}).status_code == 404
    assert env.c.post("/api/feedback", json={"message_id": "msg_none", "session_id": SID, "vote": "up"}).status_code == 404
    assert env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "maybe"}).status_code == 422


def test_regenerate_replaces_message(env):
    m = chat(env).json()
    r = env.c.post(f"/api/messages/{m['message_id']}/regenerate", json={"session_id": SID})
    assert r.status_code == 200 and r.json()["message_id"] != m["message_id"] and r.json()["conversation_id"] == m["conversation_id"] and r.json()["question"] == m["question"]
    assert env.deps.store.get_message(m["message_id"])["replaced_by"] == r.json()["message_id"]
    d = env.c.get(f"/api/conversations/{m['conversation_id']}", params={"session_id": SID}).json()
    assert [x["message_id"] for x in d["messages"]] == [r.json()["message_id"]]
    assert env.c.post(f"/api/messages/{m['message_id']}/regenerate", json={"session_id": OTHER}).status_code == 404


# ------------------------------------------------------------------------------------------------ file gốc
def test_files_serves_normal_pdf_and_inline(env):
    r = env.c.get("/api/files/hp", params={"page": 3})
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and r.headers["content-type"] == "application/pdf" and r.headers["content-disposition"] == "inline"


def test_files_blocks_pii_and_out_of_scope(env):
    r = env.c.get("/api/files/pii", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://thanglong.edu.vn/pii"       # KHÔNG phục vụ file gốc, chỉ chuyển tới URL công khai
    assert env.c.get("/api/files/pii_nourl", follow_redirects=False).status_code == 404
    r = env.c.get("/api/files/oos", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://thanglong.edu.vn/oos"
    assert env.c.get("/api/files/oos_nourl", follow_redirects=False).status_code == 404
    for d in ("pii", "pii_nourl", "oos", "oos_nourl"):
        assert b"%PDF" not in env.c.get(f"/api/files/{d}", follow_redirects=False).content


def test_files_redirect_only_to_public_hosts(env):
    env.deps.catalog.meta["pii"]["source_url"] = "https://evil.example.com/x"
    env.deps.catalog.meta["pii"]["source_urls"] = ["https://evil.example.com/x"]
    assert env.c.get("/api/files/pii", follow_redirects=False).status_code == 404


def test_files_web_redirect_status_and_unknown(env):
    r = env.c.get("/api/files/web", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://thanglong.edu.vn/web"
    assert env.c.get("/api/files/old").status_code == 200                                         # het_hieu_luc vẫn phục vụ
    assert env.c.get("/api/files/bad").status_code == 404                                         # trạng thái không hợp lệ
    assert env.c.get("/api/files/khong-co").status_code == 404


def test_files_path_traversal(env):
    assert env.c.get("/api/files/evil").status_code == 404 and env.c.get("/api/files/evil2").status_code == 404
    for bad in ("..%2Fsecret.txt", "%2e%2e%2f%2e%2e%2fetc%2fpasswd", "....//secret.txt"):
        r = env.c.get(f"/api/files/{bad}")
        assert r.status_code in (404, 422) and "BÍ MẬT" not in r.text


# ------------------------------------------------------------------------------------------------ quản trị
def test_login_wrong_and_right(env):
    r = env.c.post("/api/admin/login", json={"username": "admin", "password": "sai"})
    assert r.status_code == 401 and r.json()["code"] == "invalid_credentials"
    assert env.c.post("/api/admin/login", json={"username": "khac", "password": PW}).status_code == 401
    ok = env.c.post("/api/admin/login", json={"username": "admin", "password": PW})
    assert ok.status_code == 200 and ok.json()["token_type"] == "bearer" and SEC.verify_token(SECRET, ok.json()["access_token"])["sub"] == "admin"
    assert PW not in ok.text


def test_login_not_configured(env):
    env.deps._auth = AdminAuth(None, None, None)
    assert env.c.post("/api/admin/login", json={"username": "a", "password": "b"}).status_code == 503


@pytest.mark.parametrize("method,path", [("get", "/api/admin/documents"), ("get", "/api/admin/documents/hp"), ("get", "/api/admin/documents/hp/chunks"), ("get", "/api/admin/documents/hp/status"),
                                           ("post", "/api/admin/documents"), ("post", "/api/admin/documents/hp/reindex"), ("delete", "/api/admin/documents/hp"),
                                           ("post", "/api/admin/retrieve-test"), ("get", "/api/admin/feedback"), ("get", "/api/admin/feedback/export.csv"),
                                           ("patch", "/api/admin/feedback/fb_1")])
def test_admin_endpoints_require_token(env, method, path):
    r = getattr(env.c, method)(path)
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    assert getattr(env.c, method)(path, headers={"Authorization": "Bearer abc.def.ghi"}).status_code == 401


def test_jwt_tamper_expiry_and_alg(env):
    good = SEC.make_token(SECRET, "admin", 8)
    assert SEC.verify_token(SECRET, good)
    assert SEC.verify_token("y" * 40, good) is None
    h, b, s = good.split(".")
    assert SEC.verify_token(SECRET, f"{h}.{b}x.{s}") is None
    assert SEC.verify_token(SECRET, SEC.make_token(SECRET, "admin", 8, now=time.time() - 9 * 3600)) is None   # hết hạn sau 8 giờ
    none_alg = SEC._b64(b'{"alg":"none","typ":"JWT"}') + "." + b + "."
    assert SEC.verify_token(SECRET, none_alg) is None
    assert env.c.get("/api/admin/documents", headers={"Authorization": "Bearer " + SEC.make_token(SECRET, "admin", 8, now=time.time() - 9 * 3600)}).status_code == 401


def test_admin_documents_list_filters_and_stats(env):
    h = admin_h(env)
    d = env.c.get("/api/admin/documents", headers=h).json()
    ids = {i["doc_id"] for i in d["items"]}
    assert "hp" in ids and "oos" not in ids and "oos_nourl" not in ids                   # chỉ in_scope = true
    row = next(i for i in d["items"] if i["doc_id"] == "hp")
    assert row == {"doc_id": "hp", "title": "Quyết định học phí", "file": "hp.pdf", "category": "hoc_phi", "type": "PDF", "chunks": 14, "version": 1, "status": "indexed",
                   "updated_at": "2025-09-01"}
    assert d["stats"]["indexed_count"] >= 5 and d["stats"]["total_chunks"] >= 14 and d["total"] == len(d["items"])
    assert [i["doc_id"] for i in env.c.get("/api/admin/documents", params={"category": "quy_che", "q": "quy chế"}, headers=h).json()["items"]] == ["qc38"]
    assert env.c.get("/api/admin/documents", params={"status": "processing"}, headers=h).json()["items"] == []
    assert env.c.get("/api/admin/documents", params={"q": "học phí"}, headers=h).json()["total"] == d["total"]   # total không phụ thuộc bộ lọc
    det = env.c.get("/api/admin/documents/hp", headers=h).json()
    assert det["pages"] == 4 and det["effective_date"] == "2025-09-01" and det["indexed_at"] == "2026-11-29"
    assert env.c.get("/api/admin/documents/oos", headers=h).status_code == 404
    st = env.c.get("/api/admin/documents/hp/status", headers=h).json()
    assert st == {"doc_id": "hp", "status": "indexed", "chunks": 14}


def test_admin_chunks_filters_and_cursor(env):
    h = admin_h(env)
    r = env.c.get("/api/admin/documents/hp/chunks", params={"limit": 5}, headers=h).json()
    assert r["total"] == 14 and len(r["items"]) == 5 and r["next_cursor"] == "5"
    r2 = env.c.get("/api/admin/documents/hp/chunks", params={"limit": 5, "cursor": r["next_cursor"]}, headers=h).json()
    assert [c["chunk_id"] for c in r2["items"]][0] != r["items"][0]["chunk_id"] and set(r["items"][0]) == {"chunk_id", "doc_id", "page", "loc", "tokens", "is_table", "text"}
    assert [c["chunk_id"] for c in env.c.get("/api/admin/documents/hp/chunks", params={"type": "table"}, headers=h).json()["items"]] == ["hp::2"]
    assert env.c.get("/api/admin/documents/hp/chunks", params={"q": "650.000"}, headers=h).json()["total"] == 1
    assert env.c.get("/api/admin/documents/hp/chunks", params={"page": 3}, headers=h).json()["total"] == 1
    assert "next_cursor" not in env.c.get("/api/admin/documents/hp/chunks", params={"limit": 50}, headers=h).json()
    assert env.c.get("/api/admin/documents/hp/chunks", params={"type": "x"}, headers=h).status_code == 422


def test_reindex_and_delete_are_409_frozen(env):
    h = admin_h(env)
    for r in (env.c.post("/api/admin/documents/hp/reindex", headers=h), env.c.delete("/api/admin/documents/hp", headers=h)):
        assert r.status_code == 409 and r.json() == {"code": "frozen_index", "message": "Kho đang đóng băng cho đánh giá; thay đổi tài liệu thực hiện qua pipeline offline."}
    assert env.deps.catalog.doc_detail("hp") is not None


def test_upload_goes_to_queue_not_index_and_queue_delete_ok(env):
    h = admin_h(env)
    cfg_mb = env.deps.cfg["upload_max_mb"]
    env.deps.cfg["upload_max_mb"] = 1
    r = env.c.post("/api/admin/documents", headers=h, files={"file": ("Mẫu đơn.pdf", b"%PDF-1.4 data", "application/pdf")},
                   data={"title": "Mẫu đơn", "category": "quy_trinh", "effective_date": "2026-01-01", "replace_existing": "false"})
    assert r.status_code == 200
    row = r.json()
    assert row["status"] == "processing" and row["step"] == 1 and row["chunks"] == 0 and row["doc_id"].startswith("up_") and row["category"] == "quy_trinh" and row["type"] == "PDF"
    assert "pipeline" in row["error_message"]
    saved = list((env.tmp / "uploads").iterdir())
    assert len(saved) == 1 and saved[0].read_bytes() == b"%PDF-1.4 data"
    assert not (env.tmp / "data").exists() or not list((env.tmp / "data").rglob("*chunks*"))   # không chunk/index
    lst = env.c.get("/api/admin/documents", headers=h).json()
    assert lst["items"][0]["doc_id"] == row["doc_id"] and lst["stats"]["processing_count"] == 1
    assert env.c.get(f"/api/admin/documents/{row['doc_id']}/status", headers=h).json()["status"] == "processing"
    assert env.c.post(f"/api/admin/documents/{row['doc_id']}/reindex", headers=h).status_code == 409
    d = env.c.delete(f"/api/admin/documents/{row['doc_id']}", headers=h)
    assert d.status_code == 200 and d.json() == {"ok": True, "deleted_chunks": 0} and list((env.tmp / "uploads").iterdir()) == []
    assert env.c.delete(f"/api/admin/documents/{row['doc_id']}", headers=h).status_code == 404
    env.deps.cfg["upload_max_mb"] = cfg_mb


def test_upload_validation_url_type_size(env):
    h = admin_h(env)
    u = env.c.post("/api/admin/documents", headers=h, json={"url": "https://thanglong.edu.vn/thong-bao/x", "title": "TB", "category": "thong_bao"})
    assert u.status_code == 200 and u.json()["type"] == "Web" and u.json()["status"] == "processing"
    assert env.c.post("/api/admin/documents", headers=h, json={"url": "javascript:alert(1)", "title": "x", "category": "khac"}).status_code == 422
    assert env.c.post("/api/admin/documents", headers=h, json={"url": "https://a.vn", "title": "x", "category": "không-có"}).status_code == 422
    assert env.c.post("/api/admin/documents", headers=h, files={"file": ("a.exe", b"MZ", "application/octet-stream")}, data={"category": "khac"}).status_code == 415
    big = env.c.post("/api/admin/documents", headers=h, files={"file": ("a.pdf", b"x" * 5000, "application/pdf")}, data={"category": "khac"})   # cấu hình test: 0,001 MB
    assert big.status_code == 413 and big.json()["code"] == "file_too_large"
    assert not (env.tmp / "uploads").exists() or list((env.tmp / "uploads").iterdir()) == []


def test_retrieve_test_shape_and_gate(env):
    h = admin_h(env)
    r = env.c.post("/api/admin/retrieve-test", json={"question": "học phí?"}, headers=h).json()
    assert r["gate"] == "pass" and r["max_dense_cosine"] == 0.7 and r["max_bm25"] == 30.0
    it = r["items"][0]
    assert set(it) == {"rank", "chunk_id", "doc_id", "doc_title", "page", "loc", "excerpt", "rerank_score"} and it["doc_title"] == "Quyết định học phí" and it["page"] == 2
    only = env.c.post("/api/admin/retrieve-test", json={"question": "học phí?", "doc_id": "qc38"}, headers=h).json()["items"]
    assert [i["doc_id"] for i in only] == ["qc38"] and only[0]["rank"] == 1


def test_admin_feedback_list_patch_csv_and_test_set_file(env):
    m = chat(env).json()
    env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "down", "reason": "missing_info", "note": "thiếu, \"ngoặc\""})
    m2 = chat(env, "câu 2").json()
    env.c.post("/api/feedback", json={"message_id": m2["message_id"], "session_id": SID, "vote": "up"})
    h = admin_h(env)
    L = env.c.get("/api/admin/feedback", headers=h).json()
    assert L["stats"] == {"total": 2, "up_count": 1, "down_count": 1, "unhandled_wrong_count": 1} and L["unhandled_wrong_count"] == 1
    item = next(i for i in L["items"] if i["vote"] == "down")
    assert item["question"] == m["question"] and item["answer"] == m["answer"] and item["handled"] is False and item["in_test_set"] is False
    assert {c["chunk_id"] for c in item["chunks"]} == {"hp::1", "qc::2"} and item["chunks"][0]["doc_title"] and set(item["chunks"][0]) == {"chunk_id", "doc_id", "doc_title", "page", "rerank_score"}
    assert [i["vote"] for i in env.c.get("/api/admin/feedback", params={"tab": "up"}, headers=h).json()["items"]] == ["up"]
    assert len(env.c.get("/api/admin/feedback", params={"tab": "unhandled"}, headers=h).json()["items"]) == 1
    assert env.c.get("/api/admin/feedback", params={"tab": "lạ"}, headers=h).status_code == 422
    fid = item["feedback_id"]
    p = env.c.patch(f"/api/admin/feedback/{fid}", json={"handled": True, "in_test_set": True}, headers=h).json()
    assert p["handled"] is True and p["in_test_set"] is True
    cand = env.tmp / "eval" / "feedback_candidates.jsonl"
    lines = cand.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["question"] == m["question"] and json.loads(lines[0])["chunks"]
    env.c.patch(f"/api/admin/feedback/{fid}", json={"in_test_set": True}, headers=h)             # đã trong bộ test: không ghi trùng
    assert len(cand.read_text(encoding="utf-8").strip().splitlines()) == 1
    assert not (env.tmp / "eval" / "questions.jsonl").exists()                                      # không đụng questions.jsonl
    assert env.c.patch("/api/admin/feedback/fb_none", json={"handled": True}, headers=h).status_code == 404
    assert env.c.get("/api/admin/feedback", params={"tab": "unhandled"}, headers=h).json()["items"] == []
    csvr = env.c.get("/api/admin/feedback/export.csv", headers=h)
    assert csvr.content.startswith(b"\xef\xbb\xbf") and "text/csv" in csvr.headers["content-type"]
    body = csvr.content.decode("utf-8-sig")
    assert body.splitlines()[0].startswith('"feedback_id","message_id","danh_gia"') and '"thiếu, ""ngoặc"""' in body.replace(chr(13), "")
    assert "Sai" in body and "Đúng" in body


# ------------------------------------------------------------------------------------------------ hạn mức / vận hành
def test_rate_limit_per_session(env):
    for _ in range(5):
        assert chat(env).status_code == 200
    r = chat(env)
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    assert chat(env, sid=OTHER).status_code == 200                                                   # session khác không bị ảnh hưởng


def test_rate_limiter_window():
    t = [0.0]
    rl = RateLimiter(2, clock=lambda: t[0])
    assert rl.allow("a") and rl.allow("a") and not rl.allow("a")
    t[0] = 61
    assert rl.allow("a")


def test_budget_exceeded_503(env):
    m = chat(env).json()
    env.deps.cfg["daily_budget_usd"] = 0.0005
    env.deps.store.add_message(m["conversation_id"], "q", "a", [], "ok", None, None, None, {"cost_usd": 5.0})
    r = chat(env, "tiếp")
    assert r.status_code == 503 and r.json()["code"] == "budget_exceeded"
    assert env.c.post(f"/api/messages/{m['message_id']}/regenerate", json={"session_id": SID}).status_code == 503


def test_cors_allows_frontend_origin_only(env):
    ok = env.c.options("/api/chat", headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    bad = env.c.options("/api/chat", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in bad.headers


def test_existing_ask_and_health_unchanged(env):
    assert env.c.get("/api/health").json()["ok"] is True
    r = env.c.post("/api/ask", json={"question": ""})
    assert r.status_code == 422


def test_excerpt_parts_window():
    text = "Mở đầu. " * 100 + "Học phí là 650.000 đồng. " + "Cuối. " * 100
    b, h, a = MP.excerpt_parts(text, "Học phí 650.000 [1]")
    assert "650.000" in h and len(h) <= 500 and len(b) <= 120 and len(a) <= 120
    b0, h0, _ = MP.excerpt_parts("ngắn", "x")
    assert h0 == "ngắn" and b0 == ""


# ------------------------------------------------------------------------------------------------ đồng thời (nhiều luồng dùng chung SQLite)
def _concurrent_env(env, tmp_path, n):
    """Cache embedding THẬT (SQLite) tạo ở luồng chính như lúc warm-up, kho ứng dụng SQLite ghi ra file; LLM/API giả."""
    emb = QueryEmbedder(make_cfg(tmp_path), "small")
    emb.emb._client = FakeClient(dim=DIM)
    env.deps._store = Store(tmp_path / "app.db")
    barrier, threads = threading.Barrier(n, timeout=20), set()
    answer = env.pipe.answer

    def slow(question, user_ctx=None, config=None, mode=None, on_phase=None):
        barrier.wait()                      # ép n request chạy cùng lúc trên n luồng khác nhau
        threads.add(threading.get_ident())
        assert len(emb.embed(question)) == DIM and len(emb.embed("câu dùng chung")) == DIM
        return answer(question, user_ctx, config, mode, on_phase)

    env.pipe.answer = slow
    return threads


@pytest.mark.parametrize("accept", ["application/json", "text/event-stream"])
def test_eight_concurrent_chats(env, tmp_path, accept):
    threads = _concurrent_env(env, tmp_path, 8)
    with env.c as client, ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(lambda i: client.post("/api/chat", json={"session_id": f"sess_conc_{i}", "question": f"Học phí học lại số {i}?"}, headers={"Accept": accept}), range(8)))
    assert [r.status_code for r in rs] == [200] * 8
    if accept == "text/event-stream":
        assert all("event: done" in r.text and "event: error" not in r.text for r in rs)
    else:
        assert len({r.json()["message_id"] for r in rs}) == 8 and all(r.json()["status"] == "ok" for r in rs)
    assert len(threads) == 8
    assert env.deps.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 8


def test_concurrent_feedback_on_one_message(env, tmp_path):
    env.deps._store = Store(tmp_path / "app.db")
    mid = chat(env).json()["message_id"]
    with ThreadPoolExecutor(8) as ex:
        ids = list(ex.map(lambda i: env.deps.store.upsert_feedback(mid, SID, "up", None, str(i))["feedback_id"], range(40)))
    assert len(set(ids)) == 1
    assert env.deps.store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_embedding_cache_shared_across_threads(tmp_path):
    cache = EmbeddingCache(tmp_path / "c.sqlite")   # tạo ở luồng chính, đọc/ghi ở luồng khác
    def work(i):
        cache.put_many({f"k{i}": np.full(4, i, dtype=np.float32)})
        return cache.get_many([f"k{i}"])[f"k{i}"][0], cache.has_many([f"k{i}"])
    with ThreadPoolExecutor(8) as ex:
        out = list(ex.map(work, range(64)))
    assert [int(v) for v, _ in out] == list(range(64)) and all(h for _, h in out)
    assert cache.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    cache.close()


# ------------------------------------------------------------------------------------------------ user_ctx, tiêu đề, CSV, lỗi
def test_user_ctx_returned_on_message_and_conversation(env):
    m = chat(env).json()
    assert m["user_ctx"] == {}
    cid = m["conversation_id"]
    m2 = chat(env, "tiếp", conversation_id=cid, user_ctx={"khoa": 38, "bac_dao_tao": "dai_hoc"}).json()
    assert m2["user_ctx"] == {"khoa": 38, "bac_dao_tao": "dai_hoc"}
    assert chat(env, "nữa", conversation_id=cid).json()["user_ctx"] == m2["user_ctx"]
    d = env.c.get(f"/api/conversations/{cid}", params={"session_id": SID}).json()
    assert d["user_ctx"] == m2["user_ctx"] and [x["user_ctx"] for x in d["messages"]] == [{}, m2["user_ctx"], m2["user_ctx"]]


def test_old_database_gets_user_ctx_column(tmp_path):
    p = tmp_path / "old.db"
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL, citations_json TEXT NOT NULL DEFAULT '[]',"
               " status TEXT NOT NULL, reason TEXT, clarify_json TEXT, retrieval_meta_json TEXT, usage_json TEXT, created_at TEXT NOT NULL, replaced_by TEXT)")
    db.execute("INSERT INTO messages(id,conversation_id,question,answer,status,created_at) VALUES('msg_old','c','q','a','ok','2026-01-01')")
    db.commit()
    db.close()
    s = Store(p)
    assert s.list_messages("c")[0]["user_ctx"] == {}
    c = s.create_conversation(SID, "t")
    assert s.add_message(c["conversation_id"], "q", "a", [], "ok", None, None, None, None, {"khoa": 39})["user_ctx"] == {"khoa": 39}


@pytest.mark.parametrize("q,title", [
    ("Học phí học lại?", "Học phí học lại?"),
    ("a" * 60, "a" * 60),
    ("Em muốn hỏi sinh viên hệ chính quy khóa 38 thì mức học phí học lại mỗi tín chỉ là bao nhiêu ạ?", "Em muốn hỏi sinh viên hệ chính quy khóa 38 thì mức học phí…"),
    ("x" * 100, "x" * 59 + "…"),
    ("Dòng một\n\n  dòng hai", "Dòng một dòng hai"),
])
def test_make_title(q, title):
    assert MP.make_title(q) == title and len(MP.make_title(q)) <= 60


def test_csv_chunk_column_has_title_and_page_only(env):
    m = chat(env).json()
    env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "down"})
    body = env.c.get("/api/admin/feedback/export.csv", headers=admin_h(env)).content.decode("utf-8-sig")
    row = next(csv.DictReader(io.StringIO(body)))
    assert row["chunk_da_dung"] == "Quyết định học phí / trang 2; Quy chế đào tạo / trang 5"
    assert "điểm 0." not in body and "hp::1" not in row["chunk_da_dung"]


def test_unexpected_error_is_json_with_cors(env):
    def boom(*a, **k):
        raise ConnectionError("qdrant sk-secret")
    env.pipe.retriever.retrieve = boom
    r = env.c.post("/api/admin/retrieve-test", json={"question": "x"}, headers={**admin_h(env), "Origin": "http://localhost:3000"})
    assert r.status_code == 500 and r.json()["code"] == "internal_error" and "sk-secret" not in r.text
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_ask_validation_keeps_fastapi_detail_shape(env):
    r = env.c.post("/api/ask", json={"question": ""})
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)


# ------------------------------------------------------------------------------------------------ scripts/reset_app_db.py
def test_reset_app_db_needs_yes_then_backs_up_and_clears(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import reset_app_db as R

    p = tmp_path / "app.db"
    s = Store(p)   # vẫn mở trong lúc reset: dữ liệu mới nhất còn nằm trong file -wal
    c = s.create_conversation(SID, "t")
    m = s.add_message(c["conversation_id"], "q", "a", [], "ok", None, None, None, None)
    s.upsert_feedback(m["message_id"], SID, "up", None, None)
    s.add_upload(None, "https://thanglong.edu.vn/x", "t", "khac", None, False, None, None, "n")
    assert R.main(["--db", str(p)]) == 2 and not list(tmp_path.glob("app.db.bak-*"))
    assert len(s.list_conversations(SID)) == 1
    assert R.main(["--db", str(p), "--yes"]) == 0
    bak = next(tmp_path.glob("app.db.bak-*"))
    assert R.counts(sqlite3.connect(bak)) == {"feedback": 1, "messages": 1, "conversations": 1, "upload_queue": 1}
    assert R.counts(sqlite3.connect(p)) == {"feedback": 0, "messages": 0, "conversations": 0, "upload_queue": 0}
    assert s.create_conversation(SID, "mới")["title"] == "mới"   # schema còn nguyên


# ------------------------------------------------------------------------------------------------ phân loại từ chối
RCFG = RF.load()


@pytest.mark.parametrize("q", ["Học phí ĐH Kinh tế Quốc dân là bao nhiêu?", "Điểm chuẩn Đại học Bách khoa Hà Nội?", "Trường đại học Ngoại thương thi khi nào?",
                               "học viện Ngân hàng có học bổng không", "Cao đẳng FPT tuyển sinh thế nào", "TRƯỜNG ĐẠI HỌC BÁCH KHOA", "đh  Công nghệ thu học phí ra sao"])
def test_mentions_other_school(q):
    assert RF.mentions_other_school(q, RCFG)


@pytest.mark.parametrize("q", ["Trường Đại học Thăng Long thu học phí thế nào?", "ĐH Thăng Long có học bổng không?", "TRƯỜNG ĐẠI HỌC THĂNG LONG", "Đại học TL ở đâu",
                               "Sinh viên đại học chính quy được nghỉ mấy năm?", "Quy chế đào tạo trình độ đại học Chính quy", "sinh viên đại học K38 đóng học phí khi nào",
                               "Học phí đại học là bao nhiêu?", "Bậc đại học Khóa 38 học mấy năm?", "Đại học. Tôi hỏi học phí"])
def test_not_other_school(q):
    assert not RF.mentions_other_school(q, RCFG)


@pytest.mark.parametrize("reason,q,cos,kind", [
    ("personal_info", "Điểm của Nguyễn Văn An ở ĐH Kinh tế?", None, "personal_info"),
    ("low_score", "Thời tiết hôm nay?", 0.21, "out_of_scope"),
    ("low_score", "Học phí học lại?", 0.40, "not_found"),
    ("low_score", "Học phí học lại?", None, "not_found"),
    ("not_in_context", "Chuyện lạ?", 0.21, "not_found"),                              # cosine thấp chỉ tính khi reason = low_score
    ("not_in_context", "Học phí ĐH Kinh tế Quốc dân?", 0.66, "out_of_scope"),
    ("quote_not_in_context", "Học phí học lại?", 0.66, "not_found"),
])
def test_classify(reason, q, cos, kind):
    assert RF.classify(reason, q, cos, RCFG) == kind


@pytest.mark.parametrize("doc_type,dept", [("hoc_phi", "Phòng Tài chính – Kế toán"), ("quy_che", "Phòng Đào tạo"), ("ctdt", "Phòng Đào tạo"), ("ke_hoach", "Phòng Đào tạo"),
                                           ("lich_thi", "Phòng Đào tạo"), ("tkb", "Phòng Đào tạo"), ("quy_trinh", "Phòng Đào tạo"),
                                           ("hoc_bong", "Phòng Công tác Chính trị – Sinh viên"), ("thong_bao", "Phòng Tiếp sinh viên"), (None, "Phòng Tiếp sinh viên")])
def test_department_by_top_doc_type(doc_type, dept):
    text = RF.message_for("not_found", doc_type, RCFG)
    assert dept in text and text.endswith("Bạn thử hỏi cụ thể hơn: nêu khóa, học kỳ hoặc mã học phần.")


def _refusal(env, reason, answer="Câu chữ do mô hình tự viết [1].", cosine=0.7):
    env.pipe.answer = lambda q, ctx=None, config=None, mode=None, on_phase=None: SimpleNamespace(to_dict=lambda: ar(
        question=q, answer=answer, behavior="refuse", reason=reason, citations=cites(), checks={"relevance_gate": {"max_dense_cosine": cosine, "max_bm25": 30.0}}))


def test_refusal_uses_fixed_template_and_persists(env):
    _refusal(env, "citation_failed", "Mình chưa chắc chắn.\n[1] nguồn")
    m = chat(env, "Học phí học lại?").json()
    assert m["status"] == "no_source" and m["refusal_kind"] == "not_found" and m["citations"] == []
    assert m["answer"] == RF.message_for("not_found", "hoc_phi", RCFG) and "Phòng Tài chính – Kế toán" in m["answer"] and "chắc chắn" not in m["answer"]
    d = env.c.get(f"/api/conversations/{m['conversation_id']}", params={"session_id": SID}).json()["messages"][0]
    assert d["refusal_kind"] == "not_found" and d["answer"] == m["answer"]
    _refusal(env, "low_score", cosine=0.2)
    o = chat(env, "Thời tiết hôm nay?").json()
    assert o["refusal_kind"] == "out_of_scope" and o["answer"] == "Mình chỉ trả lời câu hỏi học vụ của Trường Đại học Thăng Long (quy chế, học phí, lịch thi, học bổng…)."
    assert "Phòng" not in o["answer"]
    _refusal(env, "personal_info", cosine=None)
    p = chat(env, "Điểm của Nguyễn Văn An?").json()
    assert p["refusal_kind"] == "personal_info" and p["answer"].startswith("Mình không thể tra cứu thông tin cá nhân")


def test_ok_and_need_khoa_have_no_refusal_kind(env):
    assert "refusal_kind" not in chat(env).json()
    assert "refusal_kind" not in chat(env, "Tín chỉ tối đa mỗi học kỳ?").json()


def test_sse_streams_the_template(env):
    _refusal(env, "not_in_context")
    r = env.c.post("/api/chat", json={"session_id": SID, "question": "x?"}, headers={"Accept": "text/event-stream"})
    blocks = [b.split("\n") for b in r.text.strip().split("\n\n")]
    done = json.loads(blocks[-1][1][6:])
    text = "".join(json.loads(b[1][6:])["text"] for b in blocks if b[0] == "event: delta")
    assert text == done["answer"] and "mô hình tự viết" not in r.text


# ------------------------------------------------------------------------------------------------ quyền riêng tư
@pytest.mark.parametrize("raw,masked", [
    ("Em là A00000 muốn hỏi", "Em là *** muốn hỏi"), ("mã a12345.", "mã ***."), ("gọi 0912345678 nhé", "gọi *** nhé"), ("sđt 0912 345 678, 0912.345.678", "sđt ***, ***"),
    ("+84 912 345 678", "***"), ("ĐT: 024 3858 7346.", "ĐT: ***."),
    ("Học phí 1.500.000 đồng, 650.000đ", "Học phí 1.500.000 đồng, 650.000đ"), ("Quyết định 0123/QĐ-ĐHTL ngày 01/09/2025", "Quyết định 0123/QĐ-ĐHTL ngày 01/09/2025"),
    ("mã học phần CS12345 và A123456", "mã học phần CS12345 và A123456"), ("năm học 2025 - 2026", "năm học 2025 - 2026"),
])
def test_mask(raw, masked):
    assert PV.mask(raw) == masked


def test_stored_text_is_masked_but_pipeline_and_response_are_not(env, tmp_path):
    env.deps._store = Store(tmp_path / "app.db")
    q = "Em là A00000, số 0912345678, học phí học lại bao nhiêu?"
    env.pipe.answer = lambda qq, ctx=None, config=None, mode=None, on_phase=None: (env.pipe.calls.append((qq, ctx)),
                                                                                  SimpleNamespace(to_dict=lambda: ar(question=qq, answer="Bạn A00000 liên hệ 0987654321 [1].", citations=cites())))[1]
    m = chat(env, q).json()
    assert env.pipe.calls[-1][0] == q and m["question"] == q and "0987654321" in m["answer"]
    d = env.c.get(f"/api/conversations/{m['conversation_id']}", params={"session_id": SID}).json()
    assert d["messages"][0]["question"] == "Em là ***, số ***, học phí học lại bao nhiêu?" and d["messages"][0]["answer"] == "Bạn *** liên hệ *** [1]."
    assert "A00000" not in d["title"] and "***" in d["title"]
    env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "down", "note": "mã A00000"})
    dump = "\n".join(env.deps.store.db.iterdump())
    assert not any(s in dump for s in ("A00000", "0912345678", "0987654321"))


def test_delete_removes_messages_and_feedback_but_keeps_test_candidates(env, tmp_path):
    env.deps._store = Store(tmp_path / "app.db")
    m = chat(env, "Câu bí mật xyzzy?").json()
    fid = env.c.post("/api/feedback", json={"message_id": m["message_id"], "session_id": SID, "vote": "down"}).json()["feedback_id"]
    h = admin_h(env)
    env.c.patch(f"/api/admin/feedback/{fid}", json={"in_test_set": True}, headers=h)
    other = chat(env, "của người khác", sid=OTHER).json()
    assert env.c.delete(f"/api/conversations/{m['conversation_id']}", params={"session_id": OTHER}).status_code == 404
    assert env.c.delete(f"/api/conversations/{m['conversation_id']}", params={"session_id": SID}).status_code == 200
    db = env.deps.store.db
    assert [db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("conversations", "messages", "feedback")] == [1, 1, 0]
    for f in tmp_path.glob("app.db*"):
        assert "xyzzy".encode() not in f.read_bytes(), f.name   # không còn trong file lẫn -wal
    cand = (env.tmp / "eval" / "feedback_candidates.jsonl").read_text(encoding="utf-8")
    assert "xyzzy" in cand and len(cand.strip().splitlines()) == 1
    assert env.c.get("/api/admin/feedback", headers=h).json()["items"] == []
    assert env.c.delete("/api/conversations", params={"session_id": OTHER}).json()["deleted"] == 1
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0 and other["message_id"]


def test_deleting_does_not_reset_daily_budget(env):
    chat(env)
    spent = env.deps.store.usd_today()
    assert spent > 0
    env.c.delete("/api/conversations", params={"session_id": SID})
    assert env.deps.store.usd_today() == spent


def test_conversation_deleted_while_answering_is_not_saved(env):
    cid = chat(env).json()["conversation_id"]
    answer = env.pipe.answer
    env.pipe.answer = lambda *a, **k: (env.deps.store.delete_conversation(cid, SID), answer(*a, **k))[1]
    assert chat(env, "câu đang chờ", conversation_id=cid).status_code == 404
    assert env.deps.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def _age(store, cid, days):
    store._x("UPDATE conversations SET updated_at=? WHERE id=?", ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"), cid))


def test_retention_purge(env):
    old, fresh = chat(env).json()["conversation_id"], chat(env, "mới").json()["conversation_id"]
    soft = chat(env, "xóa mềm cũ").json()["conversation_id"]
    env.deps.store._x("UPDATE conversations SET deleted_at='2026-01-01' WHERE id=?", (soft,))
    _age(env.deps.store, old, 31)
    _age(env.deps.store, fresh, 29)
    assert env.deps.retention_days == 30 and env.deps.purge_expired() == 2
    assert [c["conversation_id"] for c in env.c.get("/api/conversations", params={"session_id": SID}).json()] == [fresh]
    assert env.deps.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    env.deps.cfg["retention_days"] = 0
    _age(env.deps.store, fresh, 999)
    assert env.deps.purge_expired() == 0


def test_purge_runs_at_startup_and_repeats(env):
    cid = chat(env).json()["conversation_id"]
    _age(env.deps.store, cid, 40)
    with env.c:
        assert env.deps.store.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0

    async def run():
        n = []
        task = asyncio.create_task(_purge_daily(SimpleNamespace(purge_expired=lambda: n.append(1)), every=0.01))
        await asyncio.sleep(0.2)
        task.cancel()
        return len(n)

    assert asyncio.run(run()) >= 2


def test_injected_pipeline_without_deps_never_touches_real_db(monkeypatch):
    monkeypatch.setattr(AppDeps, "purge_expired", lambda self: pytest.fail("không được dọn app.db thật trong test"))
    with TestClient(create_app(FakePipeline(), health_fn=lambda: {})):
        pass


def test_privacy_info(env):
    r = env.c.get("/api/privacy-info").json()
    assert r["retention_days"] == 30 and r["title"] and all(set(x) == {"heading", "paragraphs"} and all(isinstance(p, str) for p in x["paragraphs"]) for x in r["sections"])
    text = {x["heading"]: " ".join(x["paragraphs"]) for x in r["sections"]}
    assert "30 ngày" in text["Thời gian lưu"] and "***" in text["Dữ liệu được lưu"] and "OpenAI" in text["Dịch vụ bên ngoài"] and "xóa hẳn" in text["Xóa dữ liệu"]


@pytest.mark.parametrize("accept", ["application/json", "text/event-stream"])
def test_regenerate_personal_info_repeats_refusal_without_pipeline(env, accept):
    _refusal(env, "personal_info", cosine=None)
    first = chat(env, "Điểm của sinh viên A00000 là bao nhiêu?").json()
    assert env.deps.store.get_message(first["message_id"])["personal_info"] is True
    env.pipe.answer = lambda *a, **k: pytest.fail("không được gọi pipeline với câu đã che")
    mid, seen = first["message_id"], {first["message_id"]}
    for _ in range(2):   # tạo lại bản tạo lại vẫn giữ cờ
        r = env.c.post(f"/api/messages/{mid}/regenerate", json={"session_id": SID}, headers={"Accept": accept})
        assert r.status_code == 200
        if accept == "text/event-stream":
            blocks = [b.split("\n") for b in r.text.strip().split("\n\n")]
            m = json.loads(blocks[-1][1][6:])
            assert "".join(json.loads(b[1][6:])["text"] for b in blocks if b[0] == "event: delta") == m["answer"]
        else:
            m = r.json()
        assert m["answer"] == first["answer"] and m["refusal_kind"] == "personal_info" and m["reason"] == "personal_info" and m["citations"] == []
        assert m["message_id"] not in seen and m["question"] == "Điểm của sinh viên *** là bao nhiêu?"
        assert env.deps.store.get_message(mid)["replaced_by"] == m["message_id"] and env.deps.store.get_message(m["message_id"])["personal_info"] is True
        mid = m["message_id"]
        seen.add(mid)
    d = env.c.get(f"/api/conversations/{first['conversation_id']}", params={"session_id": SID}).json()
    assert [x["message_id"] for x in d["messages"]] == [mid]
    assert env.c.post(f"/api/messages/{mid}/regenerate", json={"session_id": OTHER}).status_code == 404


def test_regenerate_personal_info_is_still_rate_limited(env):
    _refusal(env, "personal_info", cosine=None)
    mid = chat(env, "Điểm của Nguyễn Văn An?").json()["message_id"]
    codes = []
    for _ in range(5):
        r = env.c.post(f"/api/messages/{mid}/regenerate", json={"session_id": SID})
        codes.append(r.status_code)
        mid = r.json().get("message_id", mid)
    assert codes == [200, 200, 200, 200, 429]


def test_other_refusals_regenerate_through_pipeline(env):
    _refusal(env, "not_in_context")
    m = chat(env, "Học phí?").json()
    assert env.deps.store.get_message(m["message_id"])["personal_info"] is False
    env.pipe.answer = lambda q, ctx=None, config=None, mode=None, on_phase=None: SimpleNamespace(to_dict=lambda: ar(question=q, answer=CITED, citations=cites()))
    assert env.c.post(f"/api/messages/{m['message_id']}/regenerate", json={"session_id": SID}).json()["status"] == "ok"


def test_old_personal_info_rows_get_the_flag(tmp_path):
    p = tmp_path / "old.db"
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL, citations_json TEXT NOT NULL DEFAULT '[]',"
               " status TEXT NOT NULL, reason TEXT, clarify_json TEXT, retrieval_meta_json TEXT, usage_json TEXT, created_at TEXT NOT NULL, replaced_by TEXT)")
    db.executemany("INSERT INTO messages(id,conversation_id,question,answer,status,reason,created_at) VALUES(?,'c','q','a','no_source',?,'2026-01-01')",
                   [("msg_p", "personal_info"), ("msg_n", "low_score")])
    db.commit()
    db.close()
    got = {m["message_id"]: (m["personal_info"], m["refusal_kind"]) for m in Store(p).list_messages("c")}
    assert got == {"msg_p": (True, "personal_info"), "msg_n": (False, None)}


# ------------------------------------------------------------------------------------------------ v2 qua API: history, cache, log câu viết lại
def _v2_pipe(env, v2, retrieval_extra=None):
    seen = []
    env.pipe.cfg = {"v2": v2}

    def answer(q, ctx=None, config=None, mode=None, on_phase=None, **kw):
        seen.append(kw)
        return SimpleNamespace(to_dict=lambda: ar(question=q, answer=CITED, citations=cites(), retrieval={"top": [], "bac_source": "default", **(retrieval_extra or {})}))

    env.pipe.answer = answer
    return seen


def test_chat_passes_history_cache_flag_and_logs_rewrite_masked(env):
    env.deps.limiter.per_minute = 50
    seen = _v2_pipe(env, {"rewrite": {"enabled": True, "max_history": 3}, "answer_cache": {"enabled": True}}, {"rewrite": "Em A00000 hỏi học phí?", "normalize": "học phí?"})
    first = chat(env, "Câu 1, mã A00000?").json()
    cid = first["conversation_id"]
    assert seen[0] == {"use_cache": True}                                   # hội thoại mới: không có history
    _refusal_row = env.deps.store.add_message(cid, "Điểm của Trần Thị Bình?", "x", [], "no_source", "personal_info", None, None, None)
    ids = [chat(env, f"Câu {i}", conversation_id=cid).json()["message_id"] for i in (2, 3, 4)]
    assert seen[-1]["history"] == ["Câu 1, mã ***?", "Câu 2", "Câu 3"]      # 3 câu gần nhất, bản đã che, bỏ câu cá nhân
    env.c.post(f"/api/messages/{ids[1]}/regenerate", json={"session_id": SID})
    assert seen[-1] == {"history": ["Câu 1, mã ***?", "Câu 2"]}             # tạo lại: không dùng cache, chỉ các câu trước nó
    meta = env.deps.store.get_message(first["message_id"])["retrieval_meta"]
    assert meta["rewrite"] == "Em *** hỏi học phí?" and meta["normalize"] == "học phí?"


def test_chat_sends_no_v2_arguments_when_flags_off(env):
    seen = _v2_pipe(env, {"rewrite": {"enabled": False}, "answer_cache": {"enabled": False}})
    cid = chat(env).json()["conversation_id"]
    chat(env, "tiếp", conversation_id=cid)
    assert seen == [{}, {}]


def test_privacy_info_mentions_cache_only_when_enabled():
    assert "bộ nhớ đệm" not in json.dumps(PV.info(30), ensure_ascii=False) and "tối đa 7 ngày" in json.dumps(PV.info(30, 7), ensure_ascii=False)


def test_refusal_kind_uses_canonical_question_when_v2_normalizes(env):
    env.pipe.answer = lambda q, ctx=None, config=None, mode=None, on_phase=None: SimpleNamespace(to_dict=lambda: ar(
        question=q, answer="x", behavior="refuse", reason="low_score", retrieval={"top": [], "normalize": "Học phí Đại học Ngoại thương?"}))
    assert chat(env, "hp dh ngoai thuong?").json()["refusal_kind"] == "out_of_scope"
