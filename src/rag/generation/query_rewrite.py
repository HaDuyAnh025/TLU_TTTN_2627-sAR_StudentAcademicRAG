"""Tiền xử lý câu hỏi của v2 (docs/eval_plan_v2.md): A = viết lại câu trong hội thoại nhiều lượt; B = chuẩn hóa viết tắt + khôi phục dấu.

Mỗi hàm trả (câu dùng tiếp, kết quả gọi LLM, ghi chú). Đầu ra LLM không đạt kiểm tra thì giữ câu đầu vào.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from rag.retrieval.normalize import find_khoa

MAX_QUESTION_CHARS = 1000

REWRITE_SYSTEM = (
    "Bạn viết lại CÂU MỚI trong một cuộc hội thoại tra cứu học vụ đại học thành MỘT câu hỏi độc lập, đọc riêng vẫn hiểu đúng ý.\n"
    "- Chỉ bổ sung chủ đề, đối tượng, khóa, học kỳ còn thiếu, lấy từ các câu hỏi trước.\n"
    "- Không trả lời câu hỏi, không thêm thông tin không có trong hội thoại.\n"
    "- Nếu CÂU MỚI đã đủ ý hoặc chuyển sang chủ đề khác thì giữ nguyên.\n"
    "Chỉ trả về đúng câu hỏi, một dòng, không giải thích."
)

NORMALIZE_SYSTEM = (
    "Câu hỏi học vụ đại học của sinh viên có thể thiếu dấu tiếng Việt, viết tắt hoặc sai chính tả nhẹ.\n"
    "Viết lại thành tiếng Việt có dấu đầy đủ, giữ nguyên nghĩa và độ chi tiết; giữ nguyên mọi con số, mã học phần, tên riêng.\n"
    "Không thêm bất kỳ thông tin nào ngoài câu gốc, không trả lời câu hỏi."
)

NORMALIZE_SCHEMA = {"type": "json_schema", "json_schema": {"name": "chuan_hoa", "strict": True, "schema": {
    "type": "object", "properties": {"cau_hoi_chuan": {"type": "string"}}, "required": ["cau_hoi_chuan"], "additionalProperties": False}}}


def prompts_sha256() -> str:
    return hashlib.sha256((REWRITE_SYSTEM + "\n" + NORMALIZE_SYSTEM).encode("utf-8")).hexdigest()


def _one_line(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text or "").split())


# ------------------------------------------------------------------ A. viết lại trong hội thoại
def user_turns(history: list | None) -> list[str]:
    """history: chuỗi, hoặc {role, content} (định dạng test2; chỉ lấy lượt của người dùng). Cũ -> mới."""
    out = []
    for h in history or []:
        if isinstance(h, dict):
            if h.get("role", "user") != "user":
                continue
            h = h.get("content")
        if h and str(h).strip():
            out.append(str(h).strip())
    return out


KHOA_MENTION = re.compile(r"(?<!\w)(khóa|khoá|k)(\s*)(\d{2})(?!\w)", re.IGNORECASE)


def keep_declared_khoa(rewritten: str, current: str, user_ctx: dict | None) -> str | None:
    """Giữ khóa người dùng đã khai: khóa mà bản viết lại lấy từ lượt trước (không có trong câu hiện tại) và khác khóa đã khai
    thì thay bằng khóa đã khai. Trả None nếu vẫn còn xung đột (khi đó dùng câu hiện tại)."""
    declared = (user_ctx or {}).get("khoa")
    if not isinstance(declared, int) or find_khoa(current):
        return rewritten
    fixed = KHOA_MENTION.sub(lambda m: f"{m.group(1)}{m.group(2)}{declared}", rewritten)
    return fixed if all(k == declared for k in find_khoa(fixed)) else None


def rewrite_messages(question: str, history: list[str], user_ctx: dict | None) -> list[dict]:
    lines = ["Các câu hỏi trước (cũ -> mới):", *[f"{i}. {_one_line(h)}" for i, h in enumerate(history, 1)]]
    if (user_ctx or {}).get("khoa") is not None:
        lines.append(f"Người hỏi đã khai khóa {user_ctx['khoa']} (dùng khóa này, trừ khi CÂU MỚI nêu khóa khác).")
    lines.append(f"CÂU MỚI: {_one_line(question)}")
    return [{"role": "system", "content": REWRITE_SYSTEM}, {"role": "user", "content": "\n".join(lines)}]


def rewrite(llm, question: str, history: list[str], user_ctx: dict | None = None, max_tokens: int = 120):
    r = llm.chat(rewrite_messages(question, history, user_ctx), "v2_rewrite", max_tokens=max_tokens)
    raw = (r.text or "").strip()
    out = raw.strip("\"'“”").strip()
    if not out or "\n" in out or len(out) > MAX_QUESTION_CHARS or r.finish_reason == "length":
        return question, r, "dung_cau_goc: đầu ra không hợp lệ"
    kept = keep_declared_khoa(out, question, user_ctx)
    if kept is None:
        return question, r, "dung_cau_goc: xung đột khóa"
    return _one_line(kept), r, "ok"


# ------------------------------------------------------------------ B. viết tắt + khôi phục dấu
def expand_abbrev(text: str, abbrev: dict) -> str:
    out = unicodedata.normalize("NFC", text)
    for pattern, repl in abbrev.get("patterns") or []:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    table = {unicodedata.normalize("NFC", str(k)).lower(): str(v) for k, v in (abbrev.get("tokens") or {}).items()}
    return re.sub(r"\w+", lambda m: table.get(m.group(0).lower(), m.group(0)), out)


def same_numbers(a: str, b: str) -> bool:
    """Mọi chuỗi số của câu đầu vào còn trong câu chuẩn, và không có số mới."""
    return set(re.findall(r"\d+", a)) == set(re.findall(r"\d+", b))


def normalize(llm, question: str, abbrev: dict, max_tokens: int = 120):
    expanded = expand_abbrev(question, abbrev)
    msgs = [{"role": "system", "content": NORMALIZE_SYSTEM}, {"role": "user", "content": expanded}]
    r = llm.chat(msgs, "v2_normalize", response_format=NORMALIZE_SCHEMA, max_tokens=max_tokens)
    try:
        out = _one_line(json.loads(r.text)["cau_hoi_chuan"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return question, r, "dung_cau_goc: JSON lỗi"
    if not out or len(out) > MAX_QUESTION_CHARS:
        return question, r, "dung_cau_goc: đầu ra không hợp lệ"
    if not same_numbers(question, out):
        return question, r, "dung_cau_goc: số không khớp"
    return out, r, "ok"
