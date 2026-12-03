"""Phân loại câu từ chối (personal_info | out_of_scope | not_found) và lấy lời từ chối cố định từ configs/refusals.yaml.

Chỉ dùng ở tầng API sau khi pipeline đã quyết định từ chối: không đổi hành vi trả lời/từ chối.
"""
from __future__ import annotations

import re
import unicodedata

# "(trường )?(đại học|ĐH|học viện|cao đẳng) <Tên>": từ khóa không phân biệt hoa thường, <Tên> phải viết hoa (kiểm riêng)
SCHOOL_KW = re.compile(r"(?<!\w)(?:đại học|đh|học viện|cao đẳng)(?!\w) (?=(\w+))", re.IGNORECASE)


def load() -> dict:
    from rag.config import load_config
    return load_config("refusals")


def _starts_with_word(text: str, prefix: str) -> bool:
    return text.startswith(prefix) and not text[len(prefix):len(prefix) + 1].isalnum()


def mentions_other_school(question: str, cfg: dict) -> bool:
    q = " ".join(unicodedata.normalize("NFC", question or "").split())
    skip = [s.casefold() for s in [*(cfg.get("own_school_names") or []), *(cfg.get("not_school_names") or [])]]
    for m in SCHOOL_KW.finditer(q):
        word = m.group(1)
        if not word[0].isupper() or any(c.isdigit() for c in word):   # "đại học chính quy", "đại học K38"
            continue
        rest = q[m.start(1):].casefold()
        if not any(_starts_with_word(rest, s) for s in skip):
            return True
    return False


def classify(reason: str | None, question: str, max_dense_cosine: float | None, cfg: dict) -> str:
    if reason == "personal_info":
        return "personal_info"
    low = reason == "low_score" and max_dense_cosine is not None and max_dense_cosine < float(cfg["out_of_scope_max_dense_cosine"])
    return "out_of_scope" if low or mentions_other_school(question, cfg) else "not_found"


def department_for(doc_type: str | None, cfg: dict) -> str:
    return (cfg.get("departments") or {}).get(doc_type or "") or cfg["default_department"]


def message_for(kind: str, doc_type: str | None, cfg: dict) -> str:
    return " ".join(cfg["messages"][kind].split()).format(department=department_for(doc_type, cfg))
