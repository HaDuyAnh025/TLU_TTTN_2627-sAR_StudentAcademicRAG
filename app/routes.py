"""Các endpoint theo hợp đồng docs/ui-design/SPEC.md mục 6 (+ phần mở rộng, xem docs/api_contract.md).

Sinh viên: /api/chat (JSON hoặc SSE), /api/conversations*, /api/feedback, /api/messages/{id}/regenerate, /api/files/{doc_id}.
Quản trị (Bearer JWT, trừ login): /api/admin/*. KHÔNG chunk/index trực tiếp: kho đang đóng băng cho đánh giá.
Lỗi: JSON {code, message} tiếng Việt, không lộ stack trace.
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from rag.app_store import mapping as MP
from rag.app_store import privacy as PV
from rag.app_store import refusals as RF
from rag.app_store.catalog import CATEGORIES, FILE_EXT, Catalog
from rag.app_store.security import AdminAuth
from rag.app_store.store import RateLimiter, Store

log = logging.getLogger("sar.api")
ROOT = Path(__file__).resolve().parents[1]
SESSION_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")
Bac = Literal["dai_hoc", "lien_thong", "vua_lam_vua_hoc", "sau_dai_hoc", "ngan_han"]
FROZEN_MSG = "Kho đang đóng băng cho đánh giá; thay đổi tài liệu thực hiện qua pipeline offline."


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class JsonErrorMiddleware:
    """Lỗi chưa được bắt -> 500 JSON {code, message}; chỉ log loại lỗi (không log nội dung câu hỏi hay khóa)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def _send(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception as e:  # noqa: BLE001
            log.error("Lỗi chưa xử lý ở %s: %s", scope.get("path"), type(e).__name__)
            if started:
                raise
            await JSONResponse({"code": "internal_error", "message": "Máy chủ gặp lỗi. Vui lòng thử lại."}, status_code=500)(scope, receive, send)


# ---------------------------------------------------------------------------------------------- mô hình dữ liệu vào
class UserCtx(BaseModel):
    khoa: int | None = Field(default=None, ge=20, le=60)
    bac_dao_tao: Bac | None = None


class ChatIn(BaseModel):
    session_id: str
    conversation_id: str | None = None
    question: str = Field(min_length=1, max_length=1000)
    user_ctx: UserCtx | None = None

    @field_validator("session_id")
    @classmethod
    def _sid(cls, v: str) -> str:
        if not SESSION_RE.match(v):
            raise ValueError("session_id không hợp lệ")
        return v


class RegenIn(BaseModel):
    session_id: str

    @field_validator("session_id")
    @classmethod
    def _sid(cls, v: str) -> str:
        if not SESSION_RE.match(v):
            raise ValueError("session_id không hợp lệ")
        return v


class FeedbackIn(BaseModel):
    message_id: str
    session_id: str
    vote: Literal["up", "down"]
    reason: Literal["wrong_info", "irrelevant_source", "missing_info", "outdated", "other"] | None = None
    note: str | None = Field(default=None, max_length=2000)

    @field_validator("session_id")
    @classmethod
    def _sid(cls, v: str) -> str:
        if not SESSION_RE.match(v):
            raise ValueError("session_id không hợp lệ")
        return v


class LoginIn(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=200)


class RetrieveTestIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    doc_id: str | None = None


class FeedbackPatch(BaseModel):
    handled: bool | None = None
    in_test_set: bool | None = None


# ---------------------------------------------------------------------------------------------- phụ thuộc dùng chung
class AppDeps:
    """Gom cấu hình + kho lưu + danh mục tài liệu. Tạo lười (không mở DB / đọc dữ liệu lớn khi import)."""

    def __init__(self, cfg: dict | None = None, store: Store | None = None, catalog: Catalog | None = None, auth: AdminAuth | None = None,
                 groups_fn=None, indexed_docs_fn=None, root: Path = ROOT) -> None:
        self.root = root
        if cfg is None:
            from rag.config import load_config
            cfg = load_config("app")
        self.cfg = cfg
        self._store, self._catalog, self._auth = store, catalog, auth
        self._lock = threading.Lock()
        self._refusals = None
        self.groups_fn, self.indexed_docs_fn = groups_fn, indexed_docs_fn
        self.limiter = RateLimiter(int((cfg.get("rate_limit") or {}).get("per_minute", 20)))

    @property
    def store(self) -> Store:
        with self._lock:
            if self._store is None:
                self._store = Store(self.root / self.cfg["db_path"])
            return self._store

    @property
    def catalog(self) -> Catalog:
        with self._lock:
            if self._catalog is None:
                idx = self.indexed_docs_fn() if self.indexed_docs_fn else None
                self._catalog = Catalog.load(self.cfg, self.root, idx)
            return self._catalog

    @property
    def auth(self) -> AdminAuth:
        if self._auth is None:
            from rag.ingestion.vlm_ocr import _load_env
            _load_env()
            self._auth = AdminAuth.from_env(float((self.cfg.get("admin") or {}).get("jwt_hours", 8)))
        return self._auth

    @property
    def refusals(self) -> dict:
        if self._refusals is None:
            self._refusals = RF.load()
        return self._refusals

    @property
    def retention_days(self) -> int:
        return int(self.cfg.get("retention_days", 30))

    def purge_expired(self) -> int:
        n = self.store.purge_expired(self.retention_days)
        if n:
            log.info("Đã xóa %d hội thoại quá hạn lưu", n)
        return n

    def groups(self) -> dict:
        if self.groups_fn:
            return self.groups_fn()
        try:
            from rag.generation import versions as V
            return V.load_groups()
        except Exception:  # noqa: BLE001
            return {}

    def cors_origins(self) -> list[str]:
        env = os.environ.get("APP_CORS_ORIGINS")
        return [o.strip() for o in env.split(",") if o.strip()] if env else list(self.cfg.get("cors_origins") or [])


def qdrant_indexed_docs() -> set[str]:
    """doc_id có ít nhất một point trong collection C2 (nguồn sự thật cho trạng thái 'indexed')."""
    from rag.embedding.qdrant_store import connect
    from rag.embedding.settings import embedding_config
    cfg = embedding_config()
    cl, name, out, off = connect(cfg["qdrant"]["url"]), cfg["qdrant"]["collections"]["c2"], set(), None
    while True:
        pts, off = cl.scroll(name, limit=2000, offset=off, with_payload=["doc_id"], with_vectors=False)
        out |= {p.payload["doc_id"] for p in pts}
        if off is None:
            return out


# ---------------------------------------------------------------------------------------------- tiện ích
def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def delta_pieces(text: str, size: int = 20) -> list[str]:
    """Cắt ~size ký tự tại ranh giới khoảng trắng; ''.join(pieces) == text."""
    out, i, n = [], 0, len(text)
    while i < n:
        j = min(n, i + size)
        while j < n and not text[j - 1].isspace() and j - i < size * 3:
            j += 1
        out.append(text[i:j])
        i = j
    return out


def csv_cell(v) -> str:
    return '"' + str("" if v is None else v).replace('"', '""') + '"'


def register(app: FastAPI, deps: AppDeps, get_pipeline) -> None:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(JsonErrorMiddleware)   # thêm TRƯỚC CORS để nằm bên trong: phản hồi lỗi vẫn có header CORS
    app.add_middleware(CORSMiddleware, allow_origins=deps.cors_origins(), allow_methods=["*"], allow_headers=["*"], allow_credentials=False)

    @app.exception_handler(AppError)
    async def _app_error(_req: Request, e: AppError):
        return JSONResponse({"code": e.code, "message": e.message}, status_code=e.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(req: Request, e: RequestValidationError):
        if req.url.path == "/api/ask":   # giữ nguyên định dạng cũ {detail}
            return await request_validation_exception_handler(req, e)
        fields = ", ".join(sorted({".".join(str(x) for x in err["loc"][1:]) or str(err["loc"][0]) for err in e.errors()}))
        return JSONResponse({"code": "invalid_request", "message": f"Yêu cầu không hợp lệ ({fields})."}, status_code=422)

    def admin_required(request: Request) -> dict:
        h = request.headers.get("authorization") or ""
        tok = h[7:].strip() if h.lower().startswith("bearer ") else None
        who = deps.auth.check(tok) if tok else None
        if not who:
            raise AppError(401, "unauthorized", "Bạn cần đăng nhập quản trị.")
        return who

    # ================================================================== SINH VIÊN
    def prepare_chat(session_id: str, conversation_id: str | None, question: str, ctx_in: UserCtx | None) -> dict:
        """Kiểm hạn mức + hội thoại + ngữ cảnh TRƯỚC khi gọi pipeline (để lỗi trả đúng mã HTTP kể cả khi SSE)."""
        if not deps.limiter.allow(session_id):
            raise AppError(429, "rate_limited", "Bạn hỏi quá nhanh, vui lòng thử lại sau ít phút.")
        if deps.store.usd_today() >= float(deps.cfg.get("daily_budget_usd", 2.0)):
            raise AppError(503, "budget_exceeded", "Hệ thống tạm ngừng trả lời vì đã hết hạn mức chi phí trong ngày. Vui lòng quay lại vào ngày mai.")
        conv = None
        if conversation_id:
            conv = deps.store.get_conversation(conversation_id, session_id)
            if not conv:
                raise AppError(404, "not_found", "Không tìm thấy hội thoại.")
        new = {k: v for k, v in (ctx_in.model_dump() if ctx_in else {}).items() if v is not None}
        ctx = {**((conv or {}).get("user_ctx") or {}), **new}
        return {"conv": conv, "ctx": ctx, "ctx_changed": bool(new) and ctx != ((conv or {}).get("user_ctx") or {}), "question": question.strip(), "session_id": session_id}

    def v2_args(pl, prep: dict, replace_message_id: str | None) -> dict:
        """Tham số chỉ có khi cờ v2 bật: history cho viết lại câu (A), dùng cache (D, không dùng khi tạo lại)."""
        v2 = (getattr(pl, "cfg", None) or {}).get("v2") or {}
        out: dict = {}
        rw = v2.get("rewrite") or {}
        if rw.get("enabled") and prep["conv"]:
            history = deps.store.recent_questions(prep["conv"]["conversation_id"], int(rw.get("max_history", 3)), replace_message_id)
            if history:
                out["history"] = history
        if (v2.get("answer_cache") or {}).get("enabled") and not replace_message_id:
            out["use_cache"] = True
        return out

    def run_chat(prep: dict, on_phase=None, replace_message_id: str | None = None) -> dict:
        try:
            pl = get_pipeline()
            res = pl.answer(prep["question"], prep["ctx"] or None, on_phase=on_phase, **v2_args(pl, prep, replace_message_id)).to_dict()
        except AppError:
            raise
        except Exception as e:  # noqa: BLE001  (không lộ chi tiết nội bộ hay khóa API)
            if type(e).__name__ == "QuotaExhausted":
                raise AppError(503, "llm_unavailable", "Dịch vụ sinh câu trả lời tạm thời không khả dụng. Vui lòng thử lại sau.") from None
            raise AppError(500, "internal_error", "Có lỗi khi xử lý câu hỏi. Vui lòng thử lại.") from None
        conv = prep["conv"] or deps.store.create_conversation(prep["session_id"], MP.make_title(PV.mask(prep["question"])), prep["ctx"])   # che trước khi cắt
        if prep["conv"] and prep["ctx_changed"]:
            deps.store.set_conversation_ctx(conv["conversation_id"], prep["ctx"])
        f = MP.message_fields(res, deps.catalog, deps.groups(), deps.refusals)
        msg = deps.store.add_message(conv["conversation_id"], prep["question"], f["answer"], f["citations"], f["status"], f["reason"], f["clarify"], f["retrieval_meta"], f["usage"], prep["ctx"],
                                     f["refusal_kind"])
        if msg is None:
            raise AppError(404, "not_found", "Hội thoại đã bị xóa.")
        if replace_message_id:
            deps.store.mark_replaced(replace_message_id, msg["message_id"])
        return MP.to_api({**msg, "question": prep["question"], "answer": f["answer"]})   # người hỏi nhận bản chưa che; chỉ bản lưu bị che

    @app.post("/api/chat")
    async def chat(req: ChatIn, request: Request):
        prep = prepare_chat(req.session_id, req.conversation_id, req.question, req.user_ctx)
        if "text/event-stream" not in (request.headers.get("accept") or ""):
            return await run_in_threadpool(run_chat, prep)
        return StreamingResponse(stream_chat(prep), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def stream_chat(prep: dict, replace_message_id: str | None = None):
        """Chỉ stream câu trả lời ĐÃ QUA hậu kiểm (pipeline hoàn tất rồi mới chia nhỏ); trong lúc chờ chỉ gửi event 'status'."""
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()

        def phase(name: str) -> None:
            loop.call_soon_threadsafe(q.put_nowait, ("status", {"phase": name}))

        fut = loop.run_in_executor(None, lambda: run_chat(prep, phase, replace_message_id))
        while not fut.done() or not q.empty():
            try:
                ev, data = await asyncio.wait_for(q.get(), 0.05)
                yield sse(ev, data)
            except asyncio.TimeoutError:
                continue
        try:
            msg = fut.result()
        except AppError as e:
            yield sse("error", {"code": e.code, "message": e.message})
            return
        for piece in delta_pieces(msg["answer"]):
            yield sse("delta", {"text": piece})
        yield sse("done", msg)

    @app.get("/api/privacy-info")
    def privacy_info():
        from rag.config import load_config
        cache = load_config("v2").get("answer_cache") or {}
        return PV.info(deps.retention_days, int(cache.get("ttl_days", 7)) if cache.get("enabled") else None)

    @app.get("/api/conversations")
    def list_conversations(session_id: str):
        if not SESSION_RE.match(session_id):
            raise AppError(422, "invalid_request", "session_id không hợp lệ.")
        return deps.store.list_conversations(session_id)

    @app.get("/api/conversations/{conversation_id}")
    def get_conversation(conversation_id: str, session_id: str):
        conv = deps.store.get_conversation(conversation_id, session_id)
        if not conv:
            raise AppError(404, "not_found", "Không tìm thấy hội thoại.")
        msgs = []
        for m in deps.store.list_messages(conversation_id):
            msgs.append(MP.to_api(m, deps.store.feedback_for_message(m["message_id"], session_id)))
        return {"conversation_id": conv["conversation_id"], "title": conv["title"], "user_ctx": conv["user_ctx"], "messages": msgs}

    @app.delete("/api/conversations/{conversation_id}")
    def delete_conversation(conversation_id: str, session_id: str):
        if not deps.store.delete_conversation(conversation_id, session_id):
            raise AppError(404, "not_found", "Không tìm thấy hội thoại.")
        return {"ok": True}

    @app.delete("/api/conversations")
    def delete_all(session_id: str):
        if not SESSION_RE.match(session_id):
            raise AppError(422, "invalid_request", "session_id không hợp lệ.")
        return {"ok": True, "deleted": deps.store.delete_all_conversations(session_id)}

    @app.post("/api/feedback")
    def feedback(body: FeedbackIn):
        if not deps.store.get_message(body.message_id, body.session_id):
            raise AppError(404, "not_found", "Không tìm thấy câu trả lời để đánh giá.")
        fb = deps.store.upsert_feedback(body.message_id, body.session_id, body.vote, body.reason, body.note)
        return {"feedback_id": fb["feedback_id"], "status": "received"}

    def repeat_refusal(old: dict, session_id: str) -> dict:
        """Tạo lại một câu hỏi thông tin cá nhân: lặp đúng lời từ chối đã lưu. KHÔNG gọi pipeline, vì câu đã che có thể không còn bị chặn."""
        if not deps.limiter.allow(session_id):
            raise AppError(429, "rate_limited", "Bạn hỏi quá nhanh, vui lòng thử lại sau ít phút.")
        msg = deps.store.add_message(old["conversation_id"], old["question"], old["answer"], old["citations"], old["status"], old["reason"], old["clarify"],
                                     old["retrieval_meta"], None, old["user_ctx"], old["refusal_kind"])
        if msg is None:
            raise AppError(404, "not_found", "Hội thoại đã bị xóa.")
        deps.store.mark_replaced(old["message_id"], msg["message_id"])
        return MP.to_api(msg)

    @app.post("/api/messages/{message_id}/regenerate")
    async def regenerate(message_id: str, body: RegenIn, request: Request):
        old = deps.store.get_message(message_id, body.session_id)
        if not old:
            raise AppError(404, "not_found", "Không tìm thấy câu trả lời.")
        conv = deps.store.get_conversation(old["conversation_id"], body.session_id)
        if not conv:
            raise AppError(404, "not_found", "Không tìm thấy hội thoại.")
        sse_wanted = "text/event-stream" in (request.headers.get("accept") or "")
        if old["personal_info"]:
            msg = repeat_refusal(old, body.session_id)
            if not sse_wanted:
                return msg
            events = [sse("delta", {"text": p}) for p in delta_pieces(msg["answer"])] + [sse("done", msg)]
            return StreamingResponse(iter(events), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
        prep = prepare_chat(body.session_id, conv["conversation_id"], old["question"], None)
        if sse_wanted:
            return StreamingResponse(stream_chat(prep, message_id), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
        return await run_in_threadpool(run_chat, prep, None, message_id)

    @app.get("/api/files/{doc_id}")
    def files(doc_id: str, page: int | None = None):
        """page chỉ để frontend mở đúng trang (#page=); backend bỏ qua."""
        r = deps.catalog.resolve_file(doc_id)
        if r[0] == "redirect":
            return RedirectResponse(r[1], status_code=302)
        if r[0] == "file":
            return FileResponse(r[1], media_type=r[2], headers={"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"})
        raise AppError(404, "file_not_available", "Không có file gốc để xem hoặc tải.")

    # ================================================================== QUẢN TRỊ
    @app.post("/api/admin/login")
    def admin_login(body: LoginIn):
        if not deps.auth.configured:
            raise AppError(503, "admin_not_configured", "Quản trị chưa được cấu hình trên máy chủ.")
        tok = deps.auth.login(body.username, body.password)
        if not tok:
            raise AppError(401, "invalid_credentials", "Sai tên đăng nhập hoặc mật khẩu.")
        return {"access_token": tok, "token_type": "bearer"}

    def queue_row(u: dict) -> dict:
        label = "Web" if u["url"] else FILE_EXT.get(Path(u["file_name"] or "").suffix.lower(), "PDF")
        return {"doc_id": u["id"], "title": u["title"], "file": u["file_name"] or u["url"] or "", "category": u["category"], "type": label, "chunks": 0, "version": 1,
                "status": u["status"], "step": u["step"], "error_message": u["error_message"], "updated_at": u["created_at"]}

    def all_rows() -> list[dict]:
        cat = deps.catalog
        rows = [cat.doc_row(d) for d in cat.listed_docs()]
        for r in rows:
            if r["status"] == "error":
                r["error_message"] = "Chưa có chunk trong index"
        rows.sort(key=lambda r: r["updated_at"], reverse=True)
        return [queue_row(u) for u in deps.store.list_uploads()] + rows

    @app.get("/api/admin/documents")
    def admin_documents(q: str = "", category: str = "", status: str = "", _a=Depends(admin_required)):
        rows = all_rows()
        stats = {"indexed_count": sum(r["status"] == "indexed" for r in rows), "total_chunks": sum(r["chunks"] for r in rows if r["status"] == "indexed"),
                 "processing_count": sum(r["status"] == "processing" for r in rows), "error_count": sum(r["status"] == "error" for r in rows)}
        ql = q.casefold().strip()
        items = [r for r in rows if (not ql or ql in r["title"].casefold() or ql in r["file"].casefold()) and (not category or r["category"] == category)
                 and (not status or r["status"] == status)]
        return {"items": items, "stats": stats, "total": len(rows)}

    def detail_or_404(doc_id: str) -> dict:
        if doc_id.startswith("up_"):
            u = deps.store.get_upload(doc_id)
            if not u:
                raise AppError(404, "not_found", "Không tìm thấy tài liệu.")
            return {**queue_row(u), "pages": 1, "indexed_at": u["created_at"], "effective_date": u["effective_date"], "url": u["url"]}
        d = deps.catalog.doc_detail(doc_id)
        if not d:
            raise AppError(404, "not_found", "Không tìm thấy tài liệu.")
        if d["status"] == "error":
            d["error_message"] = "Chưa có chunk trong index"
        return d

    @app.get("/api/admin/documents/{doc_id}")
    def admin_document(doc_id: str, _a=Depends(admin_required)):
        return detail_or_404(doc_id)

    @app.get("/api/admin/documents/{doc_id}/status")
    def admin_document_status(doc_id: str, _a=Depends(admin_required)):
        d = detail_or_404(doc_id)
        return {k: d[k] for k in ("doc_id", "status", "step", "error_message", "chunks") if d.get(k) is not None}

    @app.get("/api/admin/documents/{doc_id}/chunks")
    def admin_chunks(doc_id: str, type: str = "all", q: str = "", page: int | None = None, cursor: str | None = None, limit: int = 10, _a=Depends(admin_required)):
        detail_or_404(doc_id)
        if type not in ("all", "text", "table"):
            raise AppError(422, "invalid_request", "type phải là all, text hoặc table.")
        try:
            cur = int(cursor) if cursor else 0
        except ValueError:
            raise AppError(422, "invalid_request", "cursor không hợp lệ.") from None
        return deps.catalog.chunks(doc_id, type, q, page, max(0, cur), max(1, min(limit, 50)))

    @app.post("/api/admin/documents")
    async def admin_add_document(request: Request, _a=Depends(admin_required)):
        """multipart (file + title, category, effective_date, replace_existing) hoặc JSON {url, title, ...}. Chỉ XẾP HÀNG, không chunk/index."""
        note = "Chờ xử lý qua pipeline đóng băng (chunk → kiểm → FROZEN → index)."
        ctype = request.headers.get("content-type") or ""
        max_bytes = int(float(deps.cfg.get("upload_max_mb", 25)) * 1024 * 1024)
        exts = {"." + e.lower() for e in deps.cfg.get("upload_exts", ["pdf", "docx", "png", "jpg", "jpeg"])}
        if ctype.startswith("multipart/form-data"):
            form = await request.form()
            up = form.get("file")
            if up is None or not hasattr(up, "filename"):
                raise AppError(422, "invalid_request", "Thiếu file tải lên.")
            ext = Path(up.filename or "").suffix.lower()
            if ext not in exts:
                raise AppError(415, "unsupported_type", f"Chỉ nhận các định dạng: {', '.join(sorted(e[1:] for e in exts))}.")
            data = await up.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise AppError(413, "file_too_large", f"File vượt quá {deps.cfg.get('upload_max_mb', 25)} MB.")
            title = (form.get("title") or Path(up.filename).stem).strip()[:300]
            category, eff, repl = str(form.get("category") or "khac"), form.get("effective_date") or None, str(form.get("replace_existing") or "").lower() in ("1", "true", "on", "yes")
            url = None
            d = deps.root / deps.cfg["uploads_dir"]
            d.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(up.filename).stem)[:80] + ext
            path = d / f"{uuid.uuid4().hex[:10]}_{safe}"
            path.write_bytes(data)
            file_name, size, fpath = up.filename, len(data), str(path)
        else:
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                raise AppError(422, "invalid_request", "Nội dung yêu cầu không hợp lệ.") from None
            url = str(body.get("url") or "").strip()
            if not re.match(r"^https?://", url):
                raise AppError(422, "invalid_request", "url phải bắt đầu bằng http:// hoặc https://.")
            title, category = str(body.get("title") or url)[:300], str(body.get("category") or "khac")
            eff, repl, file_name, size, fpath = body.get("effective_date") or None, bool(body.get("replace_existing")), None, None, None
        if category not in CATEGORIES:
            raise AppError(422, "invalid_request", "category không hợp lệ.")
        return queue_row(deps.store.add_upload(fpath, url, title, category, eff, repl, file_name, size, note))

    @app.post("/api/admin/documents/{doc_id}/reindex")
    def admin_reindex(doc_id: str, _a=Depends(admin_required)):
        raise AppError(409, "frozen_index", FROZEN_MSG)

    @app.delete("/api/admin/documents/{doc_id}")
    def admin_delete_document(doc_id: str, _a=Depends(admin_required)):
        if doc_id.startswith("up_"):
            u = deps.store.delete_upload(doc_id)
            if not u:
                raise AppError(404, "not_found", "Không tìm thấy tài liệu.")
            if u.get("file_path"):
                try:
                    p = Path(u["file_path"]).resolve()
                    p.relative_to((deps.root / deps.cfg["uploads_dir"]).resolve())
                    p.unlink(missing_ok=True)
                except (ValueError, OSError):
                    pass
            return {"ok": True, "deleted_chunks": 0}
        raise AppError(409, "frozen_index", FROZEN_MSG)

    @app.post("/api/admin/retrieve-test")
    def admin_retrieve_test(body: RetrieveTestIn, _a=Depends(admin_required)):
        pl = get_pipeline()
        res = pl.retriever.retrieve(body.question.strip(), "c2", "hybrid", None)
        cat = deps.catalog
        rows = res.candidates.get("ranked") or []
        if body.doc_id:
            rows = [r for r in rows if r["doc_id"] == body.doc_id]
        items = []
        for i, r in enumerate(rows[:10], 1):
            ch = cat.chunk_by_id.get(r["chunk_id"]) or {}
            items.append({"rank": i, "chunk_id": r["chunk_id"], "doc_id": r["doc_id"], "doc_title": cat.title(r["doc_id"]), "page": ch.get("page", 1), "loc": r.get("breadcrumb"),
                          "excerpt": (ch.get("text") or "")[:500], "rerank_score": r["score"]})
        gate = pl.gate_reason(res)
        return {"items": items, "max_dense_cosine": res.max_dense_cosine, "max_bm25": res.max_bm25, "gate": "blocked" if gate else "pass", "gate_reason": gate}

    def feedback_items() -> list[dict]:
        cat, out = deps.catalog, []
        for fb in deps.store.list_feedback():
            m = deps.store.get_message(fb["message_id"]) or {}
            chunks = []
            for c in ((m.get("retrieval_meta") or {}).get("chunks") or []):
                chunks.append({"chunk_id": c["chunk_id"], "doc_id": c["doc_id"], "doc_title": cat.title(c["doc_id"]), "page": c.get("page") or "—", "rerank_score": c.get("score") or 0})
            out.append({"feedback_id": fb["feedback_id"], "message_id": fb["message_id"], "vote": fb["vote"], "reason": fb["reason"], "note": fb["note"],
                        "question": m.get("question", ""), "answer": m.get("answer", ""), "created_at": fb["created_at"], "handled": fb["handled"],
                        "in_test_set": fb["in_test_set"], "chunks": chunks})
        return [{k: v for k, v in it.items() if v is not None} for it in out]

    @app.get("/api/admin/feedback")
    def admin_feedback(tab: Literal["all", "down", "up", "unhandled"] = "all", _a=Depends(admin_required)):
        allf = feedback_items()
        unhandled = sum(1 for f in allf if f["vote"] == "down" and not f["handled"])
        items = [f for f in allf if tab == "all" or (tab == "down" and f["vote"] == "down") or (tab == "up" and f["vote"] == "up")
                 or (tab == "unhandled" and f["vote"] == "down" and not f["handled"])]
        stats = {"total": len(allf), "up_count": sum(f["vote"] == "up" for f in allf), "down_count": sum(f["vote"] == "down" for f in allf), "unhandled_wrong_count": unhandled}
        return {"items": items, "stats": stats, "unhandled_wrong_count": unhandled}

    @app.get("/api/admin/feedback/export.csv")
    def admin_feedback_csv(_a=Depends(admin_required)):
        header = ["feedback_id", "message_id", "danh_gia", "ly_do", "ghi_chu", "cau_hoi", "cau_tra_loi", "thoi_gian", "da_xu_ly", "trong_bo_test", "chunk_da_dung"]
        lines = [",".join(csv_cell(h) for h in header)]
        for f in feedback_items():
            lines.append(",".join(csv_cell(v) for v in [f["feedback_id"], f["message_id"], "Đúng" if f["vote"] == "up" else "Sai", f.get("reason", ""), f.get("note", ""), f["question"],
                                                       f["answer"], f["created_at"], "Có" if f["handled"] else "Không", "Có" if f["in_test_set"] else "Không",
                                                       "; ".join(dict.fromkeys(f"{c['doc_title']} / trang {c['page']}" for c in f["chunks"]))]))   # không đưa điểm/chunk_id
        return Response("﻿" + "\r\n".join(lines), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="feedback.csv"'})

    @app.patch("/api/admin/feedback/{feedback_id}")
    def admin_feedback_patch(feedback_id: str, body: FeedbackPatch, _a=Depends(admin_required)):
        before = deps.store.get_feedback(feedback_id)
        if not before:
            raise AppError(404, "not_found", "Không tìm thấy phản hồi.")
        after = deps.store.update_feedback(feedback_id, body.handled, body.in_test_set)
        if after["in_test_set"] and not before["in_test_set"]:   # ghi ứng viên cho bộ test (KHÔNG đụng questions.jsonl)
            m = deps.store.get_message(after["message_id"]) or {}
            rec = {"feedback_id": feedback_id, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "vote": after["vote"], "reason": after["reason"], "note": after["note"],
                   "question": m.get("question"), "answer": m.get("answer"), "chunks": (m.get("retrieval_meta") or {}).get("chunks") or []}
            p = deps.root / deps.cfg["feedback_candidates"]
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return next(i for i in feedback_items() if i["feedback_id"] == feedback_id)
