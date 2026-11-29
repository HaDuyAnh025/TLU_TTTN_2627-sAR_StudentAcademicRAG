"""Thống kê và kiểm tự động bộ câu hỏi SAU khi duyệt (chỉ đọc, không sửa questions.jsonl).

Chạy qua `python scripts/gen_testset.py --check` (xem scripts/check_testset.py).
Kiểm trên các câu còn dùng (review.status != rejected):
  quote        answer/ask_clarify không có span, hoặc quote không khớp văn bản tại offset
  doc_loai     span thuộc doc in_scope=false, trung_voi, hoặc nằm trong vùng excluded_pii
  chi_dan      câu hỏi còn "văn bản này", "bảng này", "đợt này", "quyết định này" ...
  so_dap_an    số trong đáp án (answer_ref) không có trong các span
  refuse_span  refuse mà có span
  clarify_1doc ask_clarify mà span chỉ thuộc 1 tài liệu
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter

from . import testset as T
from ..chunking.pii import pii_table_regions

DEICTIC_Q = re.compile(r"(?<!\w)(văn bản|bảng|đợt|quyết định|thông báo|quy chế|tài liệu|danh sách|biểu)\s+(này|trên|nêu trên)(?!\w)", re.I)
NUM = re.compile(r"\d+(?:[.,/\-]\d+)*")
STATUS_LABEL = {"accepted": "Chấp nhận", "edited": "Sửa", "rejected": "Loại", "unsure": "Không chắc", "pending": "Chưa duyệt"}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s)).strip()


def _status(q: dict) -> str:
    return (q.get("review") or {}).get("status") or "pending"


def is_clarify(beh) -> bool:
    return str(beh or "").startswith("ask_clarify")


def depends_on_khoa(q: dict) -> bool:
    return bool((q.get("user_ctx") or {}).get("khoa")) or is_clarify(q.get("expected_behavior"))


def stats(rows: list[dict]) -> dict:
    live = [q for q in rows if _status(q) != "rejected"]
    return {
        "tong": len(rows),
        "status": dict(Counter(STATUS_LABEL.get(_status(q), _status(q)) for q in rows)),
        "behavior_con_dung": dict(Counter(q.get("expected_behavior") for q in live)),
        "behavior_tat_ca": dict(Counter(q.get("expected_behavior") for q in rows)),
        "doc_type_con_dung": dict(Counter(q.get("doc_type") for q in live)),
        "con_dung": len(live),
        "phu_thuoc_khoa": sorted(q["id"] for q in live if depends_on_khoa(q)),
        "phu_thuoc_khoa_chi_tiet": {"co_user_ctx_khoa": sum(1 for q in live if (q.get("user_ctx") or {}).get("khoa")),
                                    "ask_clarify": sum(1 for q in live if is_clarify(q.get("expected_behavior")))},
    }


def _nums(s: str) -> set[str]:
    out = set()
    for m in NUM.findall(s or ""):
        d = re.sub(r"\D", "", m)
        if d:
            out.add(d.lstrip("0") or "0")
    return out


def run_checks(rows: list[dict], meta: dict, docs_dir=None) -> dict[str, list[dict]]:
    res: dict[str, list[dict]] = {k: [] for k in ("quote", "doc_loai", "chi_dan", "so_dap_an", "refuse_span", "clarify_1doc")}
    pii_cache: dict[str, list[tuple[int, int]]] = {}
    for q in rows:
        if _status(q) == "rejected":
            continue
        qid, beh, spans = q["id"], q.get("expected_behavior"), q.get("expected") or []
        add = lambda k, **kw: res[k].append({"id": qid, **kw})
        if (beh == "answer" or is_clarify(beh)) and not spans:
            add("quote", loi="không có span")
        if beh == "refuse" and spans:
            add("refuse_span", n_span=len(spans))
        if is_clarify(beh) and spans and len({s["doc_id"] for s in spans}) < 2:
            add("clarify_1doc", doc=spans[0]["doc_id"], n_span=len(spans))
        if m := DEICTIC_Q.search(q.get("question", "")):
            add("chi_dan", cum=m.group(0))
        texts = []
        for i, s in enumerate(spans):
            d = s["doc_id"]
            try:
                text = T.load_doc_text(d, docs_dir)
            except Exception:
                add("quote", span=i, doc=d, loi="không đọc được văn bản")
                continue
            cs, ce, quote = s.get("char_start"), s.get("char_end"), s.get("quote") or ""
            if cs is None or ce is None or not (0 <= cs < ce <= len(text)):
                add("quote", span=i, doc=d, loi=f"offset ngoài văn bản ({cs},{ce}) len={len(text)}")
            else:
                seg = text[cs:ce]
                texts.append(seg)
                if _norm(seg) != _norm(quote):
                    add("quote", span=i, doc=d, loi="quote khác văn bản tại offset", quote=quote[:80], van_ban=seg[:80])
            v = meta.get(d)
            if v is None:
                add("doc_loai", span=i, doc=d, loi="không có trong doc_meta")
            else:
                if not v.get("in_scope"):
                    add("doc_loai", span=i, doc=d, loi="in_scope=false")
                if v.get("trung_voi"):
                    add("doc_loai", span=i, doc=d, loi=f"trung_voi -> {v['trung_voi']}")
            if cs is not None and ce is not None:
                regs = pii_cache.setdefault(d, pii_table_regions(text))
                if any(cs < b and a < ce for a, b in regs):
                    add("doc_loai", span=i, doc=d, loi="nằm trong vùng excluded_pii", char=[cs, ce])
        if beh == "answer" and q.get("answer_ref") and spans:
            miss = sorted(_nums(q["answer_ref"]) - _nums(" ".join(texts) + " " + " ".join(s.get("quote") or "" for s in spans)))
            if miss:
                add("so_dap_an", so=miss, dap_an=q["answer_ref"][:140])
    return res
