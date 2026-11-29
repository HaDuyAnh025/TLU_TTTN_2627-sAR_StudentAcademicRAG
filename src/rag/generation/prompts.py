"""Prompt trả lời có trích dẫn (có phiên bản). Đổi nội dung prompt PHẢI tăng phiên bản (v1 -> v2 -> v3) để prompt_sha256 và kết quả truy vết được.

v1: bản đầu. v2: v1 + số trang trong tiêu đề mỗi đoạn. v3: v2 + loại văn bản, ngày văn bản, phạm vi khóa trung tính trong tiêu đề mỗi đoạn,
quy tắc mới (nêu đợt/học kỳ, mức theo từng mục, nguồn chỉ nơi tra cứu) và khối quyết định hành vi khi có nhiều phiên bản theo khóa.
"""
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

# v3
SYSTEM_V3 = """Bạn là trợ lý tra cứu học vụ của Trường Đại học Thăng Long, trả lời câu hỏi của sinh viên.

QUY TẮC BẮT BUỘC:
1. Chỉ trả lời dựa trên các đoạn văn bản được cung cấp trong mục "CÁC ĐOẠN VĂN BẢN". Không dùng kiến thức ngoài.
2. Mỗi ý phải kèm trích dẫn dạng [k], với k là số thứ tự của đoạn văn bản chứa ý đó (ví dụ [1], [2]). Chỉ dùng số k có trong danh sách đoạn văn bản.
3. Cuối câu trả lời có mục "Nguồn:": mỗi dòng gồm [k] tên văn bản > Điều/Khoản hoặc mục, trang (lấy đúng số trang ghi ở đầu mỗi đoạn).
4. Nếu các đoạn văn bản không đủ để trả lời: nói rõ "Mình không tìm thấy thông tin này trong các văn bản được cung cấp", không suy đoán, không bịa.
5. Giữ nguyên số liệu, số tiền, ngày tháng, đơn vị và mã học phần đúng như trong văn bản; không làm tròn, không tự tính lại.
6. Đầu mỗi đoạn có ghi loại văn bản, ngày văn bản và "Phạm vi khóa". Nếu quy định chỉ áp dụng cho khóa / bậc / ngành nhất định, hãy nêu rõ phạm vi đó. \
"không nêu giới hạn khóa" nghĩa là văn bản KHÔNG ghi giới hạn; tuyệt đối không diễn giải thành "áp dụng cho mọi khóa" trừ khi nội dung nguồn tự ghi như vậy.
7. Số liệu lấy từ thông báo của MỘT đợt / học kỳ / năm học cụ thể (ví dụ đợt đăng ký bổ sung của học kỳ III) thì phải nêu rõ đợt / học kỳ / năm học đó; \
không trình bày thành quy định chung.
8. Nếu câu hỏi hỏi chung nhưng nguồn chỉ có mức theo từng mục (từng học phần, từng ngành, từng khóa…): nói rõ là mức tính theo từng mục, \
nêu tối đa 2 ví dụ và chỉ người hỏi tới văn bản gốc (kèm trích dẫn) để xem đầy đủ; không liệt kê tràn lan.
9. Nếu nguồn chỉ cho biết NƠI tra cứu (cổng thông tin, đường dẫn, địa điểm) thì trả lời bằng chính chỉ dẫn đó, kèm trích dẫn; đây là một câu trả lời hợp lệ, \
không nói "không tìm thấy".
10. Văn phong ngắn gọn, thân thiện, hướng tới sinh viên; dùng gạch đầu dòng khi liệt kê điều kiện hoặc thủ tục."""

# Khối thêm vào câu hỏi khi các đoạn thuộc nhiều phiên bản theo khóa mà câu hỏi không nêu khóa: mô hình trả về NHÃN hành vi ở dòng đầu
VERSION_DECISION_V3 = """LƯU Ý ĐẶC BIỆT: các đoạn trên có chứa nhiều phiên bản của cùng một văn bản, áp dụng cho các khóa khác nhau, và câu hỏi không nêu khóa.
Dòng ĐẦU TIÊN của câu trả lời phải đúng một trong ba nhãn sau, không viết gì khác trên dòng đó:
HÀNH VI: KHÔNG_TÌM_THẤY    (không đoạn nào trả lời được câu hỏi)
HÀNH VI: KHÁC_THEO_KHÓA    (có đoạn trả lời được, nhưng nội dung trả lời KHÁC NHAU giữa các khóa/phiên bản)
HÀNH VI: GIỐNG_NHAU        (có đoạn trả lời được và nội dung trả lời GIỐNG NHAU ở mọi phiên bản liên quan)
- Nếu KHÔNG_TÌM_THẤY hoặc KHÁC_THEO_KHÓA: không viết thêm gì sau dòng nhãn.
- Nếu GIỐNG_NHAU: từ dòng thứ hai viết câu trả lời đầy đủ theo các quy tắc ở trên (có trích dẫn [k] và mục "Nguồn:")."""

PROMPTS = {
    "v1": {"system": SYSTEM_V1, "user": USER_V1, "multi_version_extra": MULTI_VERSION_EXTRA, "top_doc_extra": TOP_DOC_EXTRA},
    "v2": {"system": SYSTEM_V2, "user": USER_V1, "multi_version_extra": MULTI_VERSION_EXTRA, "top_doc_extra": TOP_DOC_EXTRA, "pages": True},
    "v3": {"system": SYSTEM_V3, "user": USER_V1, "multi_version_extra": MULTI_VERSION_EXTRA, "top_doc_extra": TOP_DOC_EXTRA, "pages": True,
           "meta": True, "version_decision": VERSION_DECISION_V3},
}

# Thông báo cố định (không qua LLM)
MSG_LOW_SCORE = "Mình không tìm thấy thông tin này trong các văn bản của Trường. Bạn có thể liên hệ {contact} để được hỗ trợ."
MSG_NO_RESULTS = MSG_LOW_SCORE
MSG_ASK_KHOA = "Quy định này khác nhau theo từng khóa. Bạn là sinh viên khóa nào?"
MSG_UNCERTAIN = ("Mình chưa chắc chắn về câu trả lời nên chưa đưa ra kết luận. "
                 "Bạn có thể tham khảo trực tiếp các văn bản sau hoặc liên hệ {contact}:")
MSG_MODEL_NOT_FOUND_MARKERS = ("không tìm thấy", "không có thông tin", "không đủ thông tin")
NOTE_DROPPED = "(Một số thông tin chứa số liệu không xác minh được trong văn bản đã được lược bỏ; bạn vui lòng kiểm tra lại các nguồn bên dưới.)"

DOC_TYPE_VI = {"quy_che": "quy chế", "ctdt": "chương trình đào tạo", "quy_trinh": "quy trình", "ke_hoach": "kế hoạch", "hoc_phi": "học phí",
               "hoc_bong": "học bổng", "mon_thay_the": "môn thay thế", "lien_he": "liên hệ", "lich_thi": "lịch thi", "tkb": "thời khóa biểu",
               "thong_bao": "thông báo", "khac": "khác"}


def get_prompt(version: str) -> dict:
    if version not in PROMPTS:
        raise KeyError(f"Không có prompt phiên bản {version!r}; có: {sorted(PROMPTS)}")
    return PROMPTS[version]


def prompt_sha256(version: str) -> str:
    p = get_prompt(version)
    parts = [p["system"], p["user"], p["multi_version_extra"], p["top_doc_extra"]]
    if p.get("version_decision"):
        parts.append(p["version_decision"])
    if p.get("meta"):
        parts.append("meta-header")
    return hashlib.sha256("\n\x00\n".join(parts).encode("utf-8")).hexdigest()


def scope_label(khoa_tu: int | None, khoa_den: int | None) -> str:
    """Nhãn phạm vi áp dụng theo khóa (null = không giới hạn đầu đó)."""
    if khoa_tu is None and khoa_den is None:
        return "mọi khóa"
    if khoa_tu is not None and khoa_den is not None:
        return f"khóa {khoa_tu}" if khoa_tu == khoa_den else (f"khóa {khoa_tu} trở đi" if khoa_den >= 99 else f"khóa {khoa_tu} đến {khoa_den}")
    return f"khóa {khoa_tu} trở đi" if khoa_tu is not None else f"khóa {khoa_den} trở về trước"


def fmt_date(d) -> str:
    s = str(d or "")
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    return s


def _pages(it: dict) -> str:
    a, b = it.get("page_start"), it.get("page_end")
    if a is None:
        return ""
    return f"Trang: {a}" if b in (None, a) else f"Trang: {a}–{b}"


def header(it: dict, pages: bool = False, meta: bool = False) -> str:
    """Tiêu đề (trong ngoặc) của một đoạn. v1: Phạm vi áp dụng. v2: + Trang. v3 (meta): Loại, Ngày văn bản, Phạm vi khóa (trung tính), Trang."""
    if meta:
        scope = "không nêu giới hạn khóa" if it["scope"] == "mọi khóa" else it["scope"]
        parts = []
        if it.get("doc_type"):
            parts.append(f"Loại: {DOC_TYPE_VI.get(it['doc_type'], it['doc_type'])}")
        if it.get("date"):
            parts.append(f"Ngày văn bản: {fmt_date(it['date'])}")
        parts.append(f"Phạm vi khóa: {scope}")
        if pages and _pages(it):
            parts.append(_pages(it))
        return "; ".join(parts)
    return f"Phạm vi áp dụng: {it['scope']}" + (f"; {_pages(it)}" if pages and _pages(it) else "")


def format_context(items: list[dict], pages: bool = False, meta: bool = False) -> str:
    """items: [{text, scope, page_start?, page_end?, doc_type?, date?}] đã đánh số theo thứ tự -> "[k] (tiêu đề)" + dòng text."""
    return "\n\n".join(f"[{i}] ({header(it, pages, meta)})\n{it['text']}" for i, it in enumerate(items, 1))


def build_messages(version: str, question: str, items: list[dict], user_ctx: dict | None = None, multi_version: bool = False,
                   top_doc: bool = False, decide_versions: bool = False) -> list[dict]:
    p = get_prompt(version)
    ctx_bits = []
    if user_ctx and user_ctx.get("khoa") is not None:
        ctx_bits.append(f"khóa {user_ctx['khoa']}")
    if user_ctx and user_ctx.get("bac_dao_tao"):
        ctx_bits.append(f"bậc {user_ctx['bac_dao_tao']}")
    ctx_line = f"(Thông tin người hỏi: {', '.join(ctx_bits)})\n" if ctx_bits else ""
    extra = ""
    if decide_versions and p.get("version_decision"):
        extra = "\n" + p["version_decision"] + "\n"
    elif multi_version:
        extra = "\n" + p["multi_version_extra"] + "\n"
    elif top_doc:
        extra = "\n" + p["top_doc_extra"] + "\n"
    user = p["user"].format(question=question, ctx_line=ctx_line, context=format_context(items, p.get("pages", False), p.get("meta", False)), extra=extra)
    return [{"role": "system", "content": p["system"]}, {"role": "user", "content": user}]


def regen_feedback(problems: list[str]) -> str:
    return ("Câu trả lời trước chưa đạt: " + "; ".join(problems) +
            ". Hãy viết lại, tuân thủ đúng các quy tắc: chỉ dùng thông tin và số liệu có trong các đoạn văn bản, mỗi ý kèm trích dẫn [k] hợp lệ, "
            "và có mục \"Nguồn:\" ở cuối.")
