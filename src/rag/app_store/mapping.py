"""Ánh xạ kết quả pipeline (AnswerResult.to_dict()) sang AnswerMessage của hợp đồng API (docs/api_contract.md)."""
from __future__ import annotations

import re

from rag.app_store import privacy as PV
from rag.app_store import refusals as RF
from rag.generation import guardrails as G

REASONS = {"low_score": "low_score", "no_results": "low_score", "not_in_context": "not_in_context", "citation_failed": "not_in_context",
           "personal_info": "personal_info", "quote_not_in_context": "quote_not_in_context"}
TITLE_MAX = 60
ASK_PROMPT = "Quy định này khác nhau theo từng khóa. Bạn là sinh viên khóa nào?"
EXCERPT_MAX, CONTEXT_CHARS = 500, 120


def make_title(question: str, limit: int = TITLE_MAX) -> str:
    """Tiêu đề hội thoại <= limit ký tự (kể cả "…"): cắt ở ranh giới từ, thêm "…" khi cắt."""
    q = " ".join((question or "").split())
    if len(q) <= limit:
        return q
    head = q[:limit - 1]
    if q[limit - 1] != " " and " " in head:   # đang ở giữa một từ: lùi về hết từ trước
        head = head.rsplit(" ", 1)[0]
    return head.rstrip(" ,;:.-(") + "…"


def status_of(behavior: str) -> str:
    return {"answer": "ok", "multi_version": "ok", "refuse": "no_source", "ask_clarify": "need_khoa"}.get(behavior, "no_source")


def excerpt_parts(text: str, answer: str) -> tuple[str, str, str]:
    """(before, highlight, after): highlight <= 500 ký tự, ưu tiên đoạn chứa con số có trong câu trả lời; before/after tối đa 120 ký tự quanh đó."""
    text = text or ""
    if not text.strip():
        return "", "", ""
    pos = None
    for n in sorted(set(G.NUM_RE.findall(answer or "")), key=len, reverse=True):   # số nguyên văn như trong câu trả lời (vd 650.000)
        if len(n) >= 2 and (i := text.find(n)) >= 0:
            pos = i
            break
    start = 0
    if pos is not None and pos > EXCERPT_MAX // 3:
        start = pos - EXCERPT_MAX // 3
        seg = text[start:pos]
        j = max(seg.rfind(". "), seg.rfind(chr(10)))
        if j >= 0:
            start += j + 2          # bắt đầu ở đầu câu/dòng gần nhất thay vì giữa chừng
    end = min(len(text), start + EXCERPT_MAX)
    return text[max(0, start - CONTEXT_CHARS):start].strip(), text[start:end].strip(), text[end:end + CONTEXT_CHARS].strip()


def clarify_from(res: dict, catalog, groups: dict) -> dict:
    """{prompt, options: [{label, khoa_tu, khoa_den, value}]}: value = khóa đại diện đưa vào user_ctx (khoa_tu nếu có, ngược lại khoa_den)."""
    by_doc = {}
    for g in (groups or {}).values():
        for v in g.get("versions", []):
            by_doc[v["doc_id"]] = v
    opts = []
    for v in (res.get("followup") or {}).get("versions") or []:
        doc = v.get("doc_id") or (v.get("doc_ids") or [None])[0]
        gv = by_doc.get(doc) or {}
        m = (catalog.meta.get(doc) if catalog is not None and doc else None) or {}
        kt = gv.get("khoa_tu", m.get("khoa_tu"))
        kd = gv.get("khoa_den", m.get("khoa_den"))
        value = kt if kt is not None else kd
        if value is None:
            continue
        label = v.get("label") or ""
        opts.append({"label": label[:1].upper() + label[1:], "khoa_tu": kt, "khoa_den": kd, "value": int(value)})
    seen, uniq = set(), []
    for o in opts:
        if o["value"] not in seen:
            seen.add(o["value"])
            uniq.append(o)
    return {"prompt": ASK_PROMPT, "options": uniq}


def citations_from(res: dict, catalog) -> list[dict]:
    """Chỉ các [k] thực sự xuất hiện trong câu trả lời, giữ đúng số k."""
    answer = res.get("answer") or ""
    ks = sorted({k for k in G.extract_citations(G.split_sources(answer)[0])})   # chỉ [k] trong phần nội dung (mục Nguồn do mô hình ghi không tính)
    cits = {int(k): v for k, v in (res.get("citations") or {}).items()}
    out = []
    for k in ks:
        c = cits.get(k)
        if not c:
            continue
        src = catalog.citation_source(c["doc_id"]) if catalog is not None else {"title": c.get("breadcrumb", ""), "type": "pdf", "file": None, "url": c.get("source_url")}
        full = c.get("full_text") or c.get("excerpt") or ""
        before, hl, after = excerpt_parts(full, answer)
        item = {"n": k, "doc_id": c["doc_id"], "chunk_id": c.get("chunk_id") or "", "title": src["title"], "type": src["type"], "page": c.get("page_start"),
                "loc": c.get("breadcrumb") or None, "excerpt_highlight": hl or c.get("excerpt", "")}
        for key, val in (("file", src.get("file")), ("url", src.get("url") or (c.get("source_url") if src["type"] == "web" else None)),
                         ("excerpt_before", before or None), ("excerpt_after", after or None)):
            if val:
                item[key] = val
        if c.get("score") is not None:
            item["rerank_score"] = round(float(c["score"]), 4)
        out.append(item)
    return out


def retrieval_meta(res: dict, citations: list[dict], catalog) -> dict:
    """Lưu chunk đã dùng (ưu tiên chunk được trích dẫn, ngược lại top retrieval) + tín hiệu cổng, để màn phản hồi quản trị hiển thị."""
    rt = res.get("retrieval") or {}
    top = rt.get("top") or []
    chunks = [{"chunk_id": c["chunk_id"], "doc_id": c["doc_id"], "page": c.get("page"), "score": c.get("rerank_score")} for c in citations]
    if not chunks:
        for t in top[:5]:
            ch = catalog.chunk_by_id.get(t["chunk_id"]) if catalog is not None else None
            chunks.append({"chunk_id": t["chunk_id"], "doc_id": t["doc_id"], "page": ch["page"] if ch else None, "score": t.get("score")})
    gate = (res.get("checks") or {}).get("relevance_gate") or {}
    out = {"chunks": chunks, "top": top, "gate": {k: gate.get(k) for k in ("max_dense_cosine", "max_bm25", "min_dense_cosine", "min_bm25")},
           "bac_source": rt.get("bac_source"), "behavior": res.get("behavior")}
    for key in ("rewrite", "rewrite_note", "normalize", "normalize_note"):   # v2: câu viết lại / câu chuẩn, che trước khi lưu
        if rt.get(key):
            out[key] = PV.mask(rt[key])
    if (res.get("checks") or {}).get("cache_hit"):
        out["cache_hit"] = True
    return out


def top_doc_type(res: dict, catalog) -> str | None:
    """doc_type của chunk top-1 (để gợi ý phòng phụ trách khi not_found)."""
    top = (res.get("retrieval") or {}).get("top") or []
    if not top or catalog is None:
        return None
    return (catalog.meta.get(top[0].get("doc_id")) or {}).get("doc_type")


def message_fields(res: dict, catalog, groups: dict, refusals: dict | None = None) -> dict:
    """Trường lưu DB + trả API từ một AnswerResult.to_dict()."""
    status = status_of(res["behavior"])
    cits = citations_from(res, catalog)
    reason = REASONS.get(res.get("reason") or "", None) if status == "no_source" else None
    if status == "no_source" and reason is None:
        reason = "not_in_context"
    clarify = clarify_from(res, catalog, groups) if status == "need_khoa" else None
    answer = clarify["prompt"] if clarify and clarify["options"] else res["answer"]
    kind = None
    if status == "no_source":   # lời từ chối cố định theo loại: bỏ câu chữ của mô hình và không kèm trích dẫn
        rcfg = refusals if refusals is not None else RF.load()
        cosine = ((res.get("checks") or {}).get("relevance_gate") or {}).get("max_dense_cosine")
        rt = res.get("retrieval") or {}   # v2: câu chuẩn / câu viết lại (có dấu, đủ ý) nếu có
        kind = RF.classify(reason, rt.get("normalize") or rt.get("rewrite") or res.get("question") or "", cosine, rcfg)
        if kind == "not_found" and rt.get("canonical_other_school"):   # trúng cache theo câu gốc: không còn câu chuẩn, chỉ có cờ
            kind = "out_of_scope"
        answer, cits = RF.message_for(kind, top_doc_type(res, catalog), rcfg), []
    usage = dict(res.get("usage") or {})
    usage["timings"] = res.get("timings")
    usage["prompt_version"], usage["model"] = res.get("prompt_version"), res.get("model")
    return {"answer": answer, "citations": cits, "status": status, "reason": reason, "refusal_kind": kind, "clarify": clarify, "retrieval_meta": retrieval_meta(res, cits, catalog), "usage": usage}


def to_api(msg: dict, feedback: dict | None = None, title: str | None = None) -> dict:
    out = {"message_id": msg["message_id"], "conversation_id": msg["conversation_id"], "question": msg["question"], "answer": msg["answer"],
           "citations": msg["citations"], "status": msg["status"], "created_at": msg["created_at"], "related_questions": [], "user_ctx": msg.get("user_ctx") or {}}
    if msg.get("reason"):
        out["reason"] = msg["reason"]
    if msg.get("refusal_kind"):
        out["refusal_kind"] = msg["refusal_kind"]
    if msg.get("clarify"):
        out["clarify"] = msg["clarify"]
    if feedback:
        out["feedback"] = {k: feedback[k] for k in ("vote", "reason", "note") if feedback.get(k) is not None}
    if title:
        out["title"] = title
    return out
