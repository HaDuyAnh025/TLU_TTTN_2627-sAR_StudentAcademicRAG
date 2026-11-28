"""Prompt trả lời có trích dẫn (có phiên bản). Đổi nội dung prompt PHẢI tăng phiên bản (v1 -> v2) để prompt_sha256 và kết quả truy vết được."""
from __future__ import annotations

import hashlib

SYSTEM_V1 = """Bạn là trợ lý tra cứu học vụ của Trường Đại học Thăng Long, trả lời câu hỏi của sinh viên.

QUY TẮC BẮT BUỘC:
1. Chỉ trả lời dựa trên các đoạn văn bản được cung cấp trong mục "CÁC ĐOẠN VĂN BẢN". Không dùng kiến thức ngoài.
2. Mỗi ý phải kèm trích dẫn dạng [k], với k là số thứ tự của đoạn văn bản chứa ý đó (ví dụ [1], [2]). Chỉ dùng số k có trong danh sách đoạn văn bản.
3. Cuối câu trả lời có mục "Nguồn:": mỗi dòng gồm [k] tên văn bản > Điều/Khoản hoặc mục, trang.
4. Nếu các đoạn văn bản không đủ để trả lời: nói rõ "Mình không tìm thấy thông tin này trong các văn bản được cung cấp", không suy đoán, không bịa.
5. Giữ nguyên số liệu, số tiền, ngày tháng, đơn vị và mã học phần đúng như trong văn bản; không làm tròn, không tự tính lại.
6. Nếu một quy định chỉ áp dụng cho khóa / bậc / ngành nhất định (mỗi đoạn có ghi "Phạm vi áp dụng"), hãy nêu rõ phạm vi đó trong câu trả lời.
7. Văn phong ngắn gọn, thân thiện, hướng tới sinh viên; dùng gạch đầu dòng khi liệt kê điều kiện hoặc thủ tục."""

USER_V1 = """CÂU HỎI: {question}
{ctx_line}
CÁC ĐOẠN VĂN BẢN:
{context}
{extra}
Hãy trả lời câu hỏi theo đúng quy tắc."""

MULTI_VERSION_EXTRA = ("LƯU Ý: các đoạn trên thuộc NHIỀU PHIÊN BẢN của cùng một văn bản, áp dụng cho các khóa khác nhau và câu hỏi không nêu khóa. "
                       "Hãy trả lời TÁCH THEO TỪNG PHIÊN BẢN, ghi rõ mỗi phần áp dụng cho khóa nào; không gộp hoặc đoán phiên bản.")

# Câu hỏi không nêu khóa, các văn bản liên quan khác nhau về khóa: chỉ giữ văn bản điểm cao nhất và nói rõ phạm vi khóa của nó
TOP_DOC_EXTRA = ("LƯU Ý: câu hỏi không nêu khóa. Các đoạn trên thuộc văn bản có điểm liên quan cao nhất; "
                 "hãy nêu rõ văn bản đó áp dụng cho khóa nào (xem \"Phạm vi áp dụng\") và nhắc người hỏi kiểm tra lại nếu họ thuộc khóa khác.")

# v2 = v1 + số trang được ghi trong tiêu đề mỗi đoạn để mục "Nguồn" có trang (v1: mô hình không biết trang nên để trống)
SYSTEM_V2 = SYSTEM_V1.replace("tên văn bản > Điều/Khoản hoặc mục, trang.", "tên văn bản > Điều/Khoản hoặc mục, trang (lấy đúng số trang ghi ở đầu mỗi đoạn).")
assert SYSTEM_V2 != SYSTEM_V1

PROMPTS = {"v1": {"system": SYSTEM_V1, "user": USER_V1, "multi_version_extra": MULTI_VERSION_EXTRA, "top_doc_extra": TOP_DOC_EXTRA},
           "v2": {"system": SYSTEM_V2, "user": USER_V1, "multi_version_extra": MULTI_VERSION_EXTRA, "top_doc_extra": TOP_DOC_EXTRA, "pages": True}}

# Thông báo cố định (không qua LLM)
MSG_LOW_SCORE = "Mình không tìm thấy thông tin này trong các văn bản của Trường. Bạn có thể liên hệ {contact} để được hỗ trợ."
MSG_NO_RESULTS = MSG_LOW_SCORE
MSG_ASK_KHOA = "Quy định này khác nhau theo từng khóa. Bạn là sinh viên khóa nào?"
MSG_UNCERTAIN = ("Mình chưa chắc chắn về câu trả lời nên chưa đưa ra kết luận. "
                 "Bạn có thể tham khảo trực tiếp các văn bản sau hoặc liên hệ {contact}:")
MSG_MODEL_NOT_FOUND_MARKERS = ("không tìm thấy", "không có thông tin", "không đủ thông tin")
NOTE_DROPPED = "(Một số thông tin chứa số liệu không xác minh được trong văn bản đã được lược bỏ; bạn vui lòng kiểm tra lại các nguồn bên dưới.)"


def get_prompt(version: str) -> dict:
    if version not in PROMPTS:
        raise KeyError(f"Không có prompt phiên bản {version!r}; có: {sorted(PROMPTS)}")
    return PROMPTS[version]


def prompt_sha256(version: str) -> str:
    p = get_prompt(version)
    return hashlib.sha256("\n\x00\n".join([p["system"], p["user"], p["multi_version_extra"], p["top_doc_extra"]]).encode("utf-8")).hexdigest()


def scope_label(khoa_tu: int | None, khoa_den: int | None) -> str:
    """Nhãn phạm vi áp dụng theo khóa (null = không giới hạn đầu đó)."""
    if khoa_tu is None and khoa_den is None:
        return "mọi khóa"
    if khoa_tu is not None and khoa_den is not None:
        return f"khóa {khoa_tu}" if khoa_tu == khoa_den else (f"khóa {khoa_tu} trở đi" if khoa_den >= 99 else f"khóa {khoa_tu} đến {khoa_den}")
    return f"khóa {khoa_tu} trở đi" if khoa_tu is not None else f"khóa {khoa_den} trở về trước"


def _pages(it: dict) -> str:
    a, b = it.get("page_start"), it.get("page_end")
    if a is None:
        return ""
    return f"; Trang: {a}" if b in (None, a) else f"; Trang: {a}–{b}"


def format_context(items: list[dict], pages: bool = False) -> str:
    """items: [{text, scope, page_start?, page_end?}] đã đánh số theo thứ tự -> "[k] (Phạm vi áp dụng: ...[; Trang: ..])" + dòng text."""
    return "\n\n".join(f"[{i}] (Phạm vi áp dụng: {it['scope']}{_pages(it) if pages else ''})\n{it['text']}" for i, it in enumerate(items, 1))


def build_messages(version: str, question: str, items: list[dict], user_ctx: dict | None = None, multi_version: bool = False,
                   top_doc: bool = False) -> list[dict]:
    p = get_prompt(version)
    ctx_bits = []
    if user_ctx and user_ctx.get("khoa") is not None:
        ctx_bits.append(f"khóa {user_ctx['khoa']}")
    if user_ctx and user_ctx.get("bac_dao_tao"):
        ctx_bits.append(f"bậc {user_ctx['bac_dao_tao']}")
    ctx_line = f"(Thông tin người hỏi: {', '.join(ctx_bits)})\n" if ctx_bits else ""
    user = p["user"].format(question=question, ctx_line=ctx_line, context=format_context(items, p.get("pages", False)),
                            extra=("\n" + p["multi_version_extra"] + "\n") if multi_version else (("\n" + p["top_doc_extra"] + "\n") if top_doc else ""))
    return [{"role": "system", "content": p["system"]}, {"role": "user", "content": user}]


def regen_feedback(problems: list[str]) -> str:
    return ("Câu trả lời trước chưa đạt: " + "; ".join(problems) +
            ". Hãy viết lại, tuân thủ đúng các quy tắc: chỉ dùng thông tin và số liệu có trong các đoạn văn bản, mỗi ý kèm trích dẫn [k] hợp lệ, "
            "và có mục \"Nguồn:\" ở cuối.")
