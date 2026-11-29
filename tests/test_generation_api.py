"""Test API FastAPI: schema trả về, kiểm tra đầu vào, không lộ khóa; pipeline giả (không gọi mạng)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # để import app.main
sys.path.insert(0, str(Path(__file__).resolve().parent))      # để import test_generation

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from rag.pipeline import Pipeline  # noqa: E402
from test_generation import GOOD, ONE, FakeLLM, FakeRetriever, cfg  # noqa: E402


def client(llm=None, **over):
    p = Pipeline(cfg(**over), FakeRetriever(ONE), llm or FakeLLM(GOOD))
    return TestClient(create_app(p, health_fn=lambda: {"ok": True, "qdrant": {"ok": True}, "model": {"name": "m", "api_key_set": True}})), p


def test_ask_schema_and_citation_fields():
    c, p = client()
    r = c.post("/api/ask", json={"question": "Học phí học lại?", "khoa": 38})
    assert r.status_code == 200
    d = r.json()
    assert d["behavior"] == "answer" and d["citations"]["1"]["doc_id"] == "d1" and d["citations"]["1"]["source_url"] == "http://x/d1"
    assert set(d) >= {"question", "answer", "behavior", "reason", "citations", "checks", "retrieval", "usage", "timings", "prompt_version", "prompt_sha256", "model", "followup"}
    assert "embed_text" not in r.text and "OPENAI_API_KEY" not in r.text
    assert p.retriever.calls[0][3] == {"khoa": 38}  # khóa được truyền làm user_ctx


def test_ask_validation():
    c, _ = client()
    assert c.post("/api/ask", json={"question": ""}).status_code == 422
    assert c.post("/api/ask", json={}).status_code == 422
    assert c.post("/api/ask", json={"question": "x", "khoa": 5}).status_code == 422
    assert c.post("/api/ask", json={"question": "x", "mode": "bậy"}).status_code == 422
    assert c.post("/api/ask", json={"question": "x" * 1001}).status_code == 422


def test_ask_refusal_and_clarify_behaviors_over_api():
    c, _ = client()
    d = c.post("/api/ask", json={"question": "Điểm của sinh viên Nguyễn Văn An là bao nhiêu?"}).json()
    assert d["behavior"] == "refuse" and d["reason"] == "personal_info"


def test_ask_errors_do_not_leak_internals():
    class Boom:
        def answer(self, *a, **k):
            raise RuntimeError("sk-SECRET-KEY-123 trong lỗi nội bộ")
    c = TestClient(create_app(Boom(), health_fn=lambda: {}))
    r = c.post("/api/ask", json={"question": "x"})
    assert r.status_code == 500 and "sk-SECRET" not in r.text and "RuntimeError" in r.text


def test_health_and_index():
    c, _ = client()
    h = c.get("/api/health").json()
    assert h["ok"] is True and "api_key" not in str(h).replace("api_key_set", "")
    page = c.get("/")
    assert page.status_code == 200 and 'lang="vi"' in page.text and "/api/ask" in page.text


def test_startup_warmup_reported_in_health_and_not_in_ask_latency():
    pl = Pipeline(cfg(), FakeRetriever(ONE), FakeLLM(GOOD))
    app = create_app(pl, health_fn=lambda: {"ok": True}, warmup=True)
    with TestClient(app) as c:  # chạy lifespan -> warm-up trước khi nhận yêu cầu
        h = c.get("/api/health").json()
        assert h["warmup"] is not None and "total" in h["warmup"] and "tokenizer_bm25" in h["warmup"]
        d = c.post("/api/ask", json={"question": "Học phí học lại?"}).json()
        assert "warmup" not in d["timings"]
    cold = TestClient(create_app(pl, health_fn=lambda: {"ok": True}))  # pipeline inject: mặc định không warm-up
    assert cold.get("/api/health").json()["warmup"] is None
