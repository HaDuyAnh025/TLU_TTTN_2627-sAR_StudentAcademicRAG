"""API trả lời (FastAPI) + giao diện demo một trang.

Chạy local (từ thư mục gốc repo):  uvicorn app.main:app --port 8000   rồi mở http://localhost:8000
POST /api/ask {question, khoa?, bac_dao_tao?, config?, mode?} -> AnswerResult (không có embed_text/content đầy đủ; không có khóa API)
GET  /api/health -> trạng thái Qdrant + mô hình (chỉ cho biết có/không có khóa, không trả khóa)
Hợp đồng cho frontend Next.js (/api/chat, /api/conversations, /api/feedback, /api/files, /api/admin/...): app/routes.py, docs/api_contract.md
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

log = logging.getLogger("sar.app")
PURGE_EVERY_S = 24 * 3600
STATIC = Path(__file__).resolve().parent / "static"
Bac = Literal["dai_hoc", "lien_thong", "vua_lam_vua_hoc", "sau_dai_hoc", "ngan_han"]


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    khoa: int | None = Field(default=None, ge=20, le=60)
    bac_dao_tao: Bac | None = None
    config: Literal["c1", "c2", "c3", "c2_novlm"] | None = None
    mode: Literal["dense", "bm25", "hybrid", "hybrid_rerank", "hybrid_rerank_fused"] | None = None


class Citation(BaseModel):
    doc_id: str | None = None
    breadcrumb: str = ""
    page_start: int | None = None
    page_end: int | None = None
    source_url: str | None = None
    scope: str = ""
    excerpt: str = ""


class AskResponse(BaseModel):
    question: str
    answer: str
    behavior: Literal["answer", "refuse", "ask_clarify", "multi_version"]
    reason: str | None = None
    citations: dict[str, Citation] = {}
    checks: dict = {}
    retrieval: dict = {}
    usage: dict = {}
    timings: dict = {}
    prompt_version: str = ""
    prompt_sha256: str = ""
    model: str = ""
    followup: dict | None = None


def _default_health() -> dict:
    from rag.embedding.qdrant_store import connect
    from rag.embedding.settings import embedding_config
    from rag.generation.llm import llm_config
    from rag.ingestion.vlm_ocr import _load_env
    _load_env()
    cfg, out = embedding_config(), {}
    try:
        names = {c.name for c in connect(cfg["qdrant"]["url"]).get_collections().collections}
        want = list(cfg["qdrant"]["collections"].values())
        out["qdrant"] = {"ok": all(w in names for w in want), "missing": [w for w in want if w not in names]}
    except Exception as e:  # noqa: BLE001
        out["qdrant"] = {"ok": False, "error": type(e).__name__}
    lc = llm_config()
    out["model"] = {"name": lc["model"], "api_key_set": bool(os.environ.get("OPENAI_API_KEY")), "prompt_version": lc["prompt_version"]}
    out["ok"] = out["qdrant"]["ok"] and out["model"]["api_key_set"]
    return out


async def _purge_once(deps) -> None:
    try:
        await asyncio.to_thread(deps.purge_expired)
    except Exception as e:  # noqa: BLE001  (lỗi dọn dữ liệu không được làm sập API)
        log.error("Không dọn được hội thoại quá hạn: %s", type(e).__name__)


async def _purge_daily(deps, every: float = PURGE_EVERY_S) -> None:
    while True:
        await asyncio.sleep(every)
        await _purge_once(deps)


def create_app(pipeline=None, health_fn=None, warmup: bool | None = None, deps=None) -> FastAPI:
    """warmup: khởi động trước khi nhận yêu cầu (pyvi, tiktoken, Qdrant, client OpenAI, reranker nếu bật) để yêu cầu đầu tiên không bị cold start.
    Mặc định chỉ bật khi dùng pipeline thật (không inject); thời gian warm-up báo ở /api/health và KHÔNG tính vào latency của từng câu."""
    state = {"pipeline": pipeline, "warmup": None}
    do_warm = (pipeline is None) if warmup is None else warmup
    do_purge = pipeline is None or deps is not None   # test chỉ inject pipeline thì không được đụng data/app/app.db

    lock = threading.Lock()

    def get_pipeline():
        with lock:
            if state["pipeline"] is None:
                from rag.generation.llm import app_llm_config
                from rag.pipeline import Pipeline
                state["pipeline"] = Pipeline(app_llm_config())   # configs/v2.yaml: app_enabled
        return state["pipeline"]

    @asynccontextmanager
    async def lifespan(_app):
        if do_warm:
            state["warmup"] = get_pipeline().warmup()
        task = None
        if do_purge:
            await _purge_once(app_deps)
            task = asyncio.create_task(_purge_daily(app_deps))
        yield
        if task:
            task.cancel()

    app = FastAPI(title="sAR - Trợ lý tra cứu học vụ", version="1", lifespan=lifespan)

    @app.get("/api/health")
    def health() -> dict:
        h = dict((health_fn or _default_health)())
        h["warmup"] = state["warmup"]
        return h

    @app.post("/api/ask", response_model=AskResponse)
    def ask(req: AskRequest) -> dict:
        ctx = {k: v for k, v in (("khoa", req.khoa), ("bac_dao_tao", req.bac_dao_tao)) if v is not None} or None
        try:
            res = get_pipeline().answer(req.question.strip(), ctx, req.config, req.mode)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001  (không lộ chi tiết nội bộ hay khóa API)
            name = type(e).__name__
            if name == "QuotaExhausted":
                raise HTTPException(503, "Dịch vụ sinh câu trả lời tạm thời không khả dụng (hết hạn mức).")
            raise HTTPException(500, f"Lỗi xử lý câu hỏi ({name}).")
        return res.to_dict()

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    # Hợp đồng SPEC mục 6 (chat/SSE, hội thoại, phản hồi, file gốc, quản trị): xem app/routes.py và docs/api_contract.md
    from app.routes import AppDeps, qdrant_indexed_docs, register
    app_deps = deps or AppDeps(indexed_docs_fn=qdrant_indexed_docs)
    register(app, app_deps, get_pipeline)

    return app


app = create_app()
