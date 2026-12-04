"""Chặn sớm và hậu kiểm cho câu trả lời: thông tin cá nhân, đa phiên bản theo khóa, trích dẫn [k], số liệu có trong context."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation

# ------------------------------------------------------------------------------------------------ thông tin cá nhân
PERSONAL_KW = re.compile(
    r"\b(điểm|bảng điểm|kết quả|gpa|cpa|thôi học|buộc thôi học|cảnh báo|học phí|công nợ|nợ môn|xếp loại|xếp hạng|học bổng|lịch học|lịch thi|rèn luyện)\b", re.I)
# "điểm em khóa 38 ..." (KHÔNG có "của") là người hỏi tự giới thiệu khóa, không phải xin điểm của mình
STRONG_PERSONAL_SELF = re.compile(
    r"\b(điểm|bảng điểm|điểm số|kết quả học tập|gpa|cpa|công nợ|nợ môn)\s+(?:(của)\s+)?(tôi|em|mình|tớ)\b(?(2)|(?!\s+(?:là\s+sinh\s+viên\s+)?(?:khóa|khoá|k)\s*\d{2}\b))", re.I)
STUDENT_CODE = re.compile(r"(?<![A-Za-z0-9])a\d{5}(?![A-Za-z0-9])", re.I)   # mã sinh viên: A + 5 số (mã học phần là 2–4 chữ + 3–4 số)
# được gọi rõ là mã sinh viên: chặn dù không có từ khóa nào khác
NAMED_STUDENT_CODE = re.compile(r"\b(?:mssv|msv|mã\s+sv|mã\s+sinh\s+viên|mã\s+số\s+sinh\s+viên)\s*(?:của\s+(?:em|tôi|mình)\s*)?(?:là\s*)?[:\-]?\s*a\d{5}(?![A-Za-z0-9])", re.I)
PROFILE_KW = re.compile(r"\bhồ sơ\b", re.I)   # chỉ tính khi họ tên đứng sau từ chỉ người ("hồ sơ của ...", "bạn ...")
ID_RE = re.compile(r"\b(?:mssv|msv|mã sinh viên|mã số sinh viên)\s*[:\-]?\s*[A-Za-z0-9]{6,12}\b|\b\d{8,10}\b", re.I)
NAME_CUES = {"của", "bạn", "em", "anh", "chị", "sinh", "viên", "sv", "tên", "cô", "thầy"}
# Họ phổ biến: chuỗi viết hoa bắt đầu bằng họ thì luôn coi là họ tên, kể cả đứng sau "môn"/"ngành"
SURNAMES = set("Nguyễn Trần Lê Phạm Hoàng Huỳnh Phan Vũ Võ Đặng Bùi Đỗ Hồ Ngô Dương Lý Đinh Đào Đoàn Trịnh Trương Lâm Mai Cao Hà Lương".split())
SUBJECT_CUES = ("học phần", "môn", "môn học", "ngành")   # sau đó là tên học phần / ngành, không phải người
# Từ viết hoa thường gặp trong tên cơ quan/văn bản: không coi là họ tên
INSTITUTION = {w.lower() for w in (
    "Trường Đại Học Thăng Long Phòng Điều Khoản Quy Chế Quyết Định Thông Báo Bộ Giáo Dục Đào Tạo Việt Nam Hà Nội Khoa Khóa Khoá Chương Trình "
    "Sinh Viên Hiệu Trưởng Tiếp Tài Chính Kế Toán Công Nghệ Tin Kinh Tế Quản Lý Sau Hội Đồng Ban Giám Hiệu Thư Viện Ký Túc Xá").split()}


def _name_runs(text: str) -> list[tuple[list[str], str]]:
    """Các chuỗi >= 2 từ viết hoa kiểu Title Case liên tiếp (không phải từ khóa cơ quan, tên ngoại ngữ, tên học phần/ngành),
    kèm từ đứng ngay trước chuỗi (chữ thường)."""
    toks = re.findall(r"[^\W\d_]+|\S", unicodedata.normalize("NFC", text))
    runs: list[tuple[list[str], str]] = []
    cur: list[str] = []
    start = 0

    def close() -> None:
        words, at = list(cur), start
        while words and words[0] == "Tiếng":   # "Tiếng Anh", "Tiếng Trung": tên ngoại ngữ
            words, at = words[2:], at + 2
        before = " ".join(toks[max(0, at - 2):at]).lower()
        subject = any(before == c or before.endswith(" " + c) for c in SUBJECT_CUES)
        if len(words) >= 2 and (words[0] in SURNAMES or not subject):
            runs.append((words, toks[at - 1].lower() if at else ""))

    for i, tok in enumerate(toks):
        if tok.isalpha() and tok[0].isupper() and tok[1:].islower() and tok.lower() not in INSTITUTION:
            if not cur:
                start = i
            cur.append(tok)
        else:
            close()
            cur = []
    close()
    return runs


def _name_tokens(text: str) -> list[list[str]]:
    return [words for words, _ in _name_runs(text)]


def is_personal_query(text: str) -> tuple[bool, str]:
    """Câu hỏi thông tin cá nhân của một người cụ thể: (họ tên hoặc mã sinh viên) + từ khóa điểm/kết quả/thôi học/cảnh báo/học phí…;
    câu nêu rõ "mã SV A…"; "hồ sơ" của một người có tên; hoặc "điểm của tôi/em/mình" (hệ thống không biết người hỏi là ai).
    Mã học phần (2–4 chữ + 3–4 số) và "em khóa NN" không phải dữ liệu cá nhân. Trả (đúng/sai, lý do)."""
    t = unicodedata.normalize("NFC", text)
    if STRONG_PERSONAL_SELF.search(t):
        return True, "ngôi thứ nhất + điểm/kết quả cá nhân"
    if NAMED_STUDENT_CODE.search(t):
        return True, "mã sinh viên"
    if PROFILE_KW.search(t) and any(prev in NAME_CUES for _, prev in _name_runs(t)):
        return True, "họ tên + hồ sơ"
    if not PERSONAL_KW.search(t):
        return False, ""
    if ID_RE.search(t) or STUDENT_CODE.search(t):
        return True, "mã sinh viên + từ khóa cá nhân"
    if _name_tokens(t):
        return True, "họ tên + từ khóa cá nhân"
    return False, ""


# ------------------------------------------------------------------------------------------------ đa phiên bản theo khóa
def _norm_title(t: str | None) -> str:
    """Tiêu đề chuẩn hóa (chữ thường, bỏ dấu câu, GIỮ chữ số): hai văn bản chỉ khác số khóa trong tiêu đề (vd "Khoá 38" / "Khoá 39")
    là HAI văn bản khác nhau; các phiên bản của cùng một văn bản gốc (vd Quy chế đào tạo 2024/2025/2026) có tiêu đề trùng."""
    t = unicodedata.normalize("NFC", t or "").lower()
    t = re.sub(r"[^\w\s]|_", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def detect_versions(chunks: list[dict], top: int = 5) -> list[dict]:
    """chunks: payload các chunk theo thứ hạng (có doc_id, title, khoa_tu, khoa_den). Chỉ xét `top` chunk đầu (mặc định top-5). Có nhiều phiên bản khi
    >= 2 chunk trong top thuộc CÙNG một văn bản gốc (cùng tiêu đề chuẩn hóa) nhưng khác phạm vi khóa (khoa_tu, khoa_den) và khác doc_id.
    Trả [{khoa_tu, khoa_den, doc_ids, title}] (sắp theo khóa) hoặc []."""
    groups: dict[str, dict[tuple, set]] = {}
    count: dict[str, int] = {}
    titles: dict[str, str] = {}
    for c in chunks[:top]:
        k = _norm_title(c.get("title"))
        if not k:
            continue
        groups.setdefault(k, {}).setdefault((c.get("khoa_tu"), c.get("khoa_den")), set()).add(c["doc_id"])
        count[k] = count.get(k, 0) + 1
        titles.setdefault(k, c.get("title"))
    best: list[dict] = []
    for k, vers in groups.items():
        docs = set().union(*vers.values())
        if count[k] >= 2 and len(vers) >= 2 and len(docs) >= 2:
            cand = [{"khoa_tu": a, "khoa_den": b, "doc_ids": sorted(d), "title": titles[k]} for (a, b), d in vers.items()]
            if len(cand) > len(best):
                best = cand
    return sorted(best, key=lambda v: v["khoa_tu"] if v["khoa_tu"] is not None else -1)  # bản "khóa trở về trước" (khoa_tu null) đứng đầu


# ------------------------------------------------------------------------------------------------ nhãn hành vi (nhiều phiên bản)
LABELS = {"khong tim thay": "not_found", "khac theo khoa": "different", "giong nhau": "same", "tra loi": "answer"}
LABEL_RE = re.compile(r"h[aà]nh\s*vi\s*:\s*([^\n]+)", re.I)


def _plain(s: str) -> str:
    s = unicodedata.normalize("NFD", s.lower().replace("đ", "d"))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z]+", " ", s).strip()


def parse_behavior_label(text: str) -> tuple[str | None, str]:
    """Dòng đầu cố định "HÀNH VI: KHÔNG_TÌM_THẤY | KHÁC_THEO_KHÓA | GIỐNG_NHAU". Trả (not_found | different | same | answer | None nếu không đọc được, phần còn lại)."""
    lines = text.strip().split("\n")
    first = next((i for i, l in enumerate(lines) if l.strip()), None)
    if first is None:
        return None, ""
    m = LABEL_RE.search(lines[first])
    if not m:
        return None, text.strip()
    label = LABELS.get(_plain(m.group(1)))
    return label, "\n".join(lines[first + 1:]).strip()


# ------------------------------------------------------------------------------------------------ trích dẫn
CITE_RE = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
SOURCES_RE = re.compile(r"(?im)^\s*(?:\*\*)?\s*nguồn\s*(?:\*\*)?\s*:?.*$")


def split_sources(text: str) -> tuple[str, str]:
    """Tách (phần nội dung, mục "Nguồn" ở cuối nếu có)."""
    m = SOURCES_RE.search(text)
    return (text[:m.start()], text[m.start():]) if m else (text, "")


def extract_citations(text: str) -> list[int]:
    out: list[int] = []
    for m in CITE_RE.finditer(text):
        out += [int(x) for x in re.findall(r"\d+", m.group(1))]
    return out


def check_citations(text: str, n_context: int) -> dict:
    """Mọi [k] phải có k trong 1..n_context; phải có >= 1 trích dẫn. Chỉ xét phần nội dung (trước mục Nguồn) để tìm trích dẫn hợp lệ,
    nhưng trích dẫn sai ở mục Nguồn cũng bị tính là lỗi."""
    body, src = split_sources(text)
    cited = extract_citations(text)
    invalid = sorted({k for k in cited if not (1 <= k <= n_context)})
    in_body = [k for k in extract_citations(body) if 1 <= k <= n_context]
    return {"ok": bool(in_body) and not invalid, "cited": sorted(set(cited)), "invalid": invalid, "missing": not in_body, "has_sources_section": bool(src)}


# ------------------------------------------------------------------------------------------------ số liệu
NUM_RE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*(?![\w])")
CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-ZĐ]{2,4}\s?\d{2,4}(?![A-Za-z0-9])")


def norm_number(tok: str) -> str:
    """4,0 = 4.0 = 4; 650.000 = 650000 (dấu chấm ngăn cách nghìn)."""
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", tok):
        tok = tok.replace(".", "")
    else:
        tok = tok.replace(",", ".")
    try:
        d = Decimal(tok)
    except InvalidOperation:
        return tok
    s = format(d.normalize(), "f")
    return s


def _strip_markers(text: str) -> str:
    text = CITE_RE.sub(" ", text)
    return re.sub(r"(?m)^\s*(?:[-*•]\s*)?\(?\d{1,2}[.)]\s+", " ", text)  # số thứ tự đầu dòng "1. ", "2) "


def extract_numbers(text: str) -> set[str]:
    return {norm_number(m.group(0)) for m in NUM_RE.finditer(_strip_markers(text))}


def extract_codes(text: str) -> set[str]:
    return {re.sub(r"\s", "", m.group(0)).upper() for m in CODE_RE.finditer(text) if re.search(r"\d", m.group(0))}


def unsupported_values(answer: str, context_text: str, question: str = "") -> dict:
    """Số / mã học phần trong câu trả lời (không tính mục Nguồn và các [k]) mà KHÔNG có trong context (hoặc câu hỏi). Số trong câu hỏi
    được coi là có căn cứ (người dùng tự nêu). Trả {numbers: [...], codes: [...]}."""
    body, _ = split_sources(answer)
    ok_nums = extract_numbers(context_text) | extract_numbers(question)
    ok_codes = extract_codes(context_text) | extract_codes(question)
    bad_n = sorted(n for n in extract_numbers(body) if n not in ok_nums)
    bad_c = sorted(c for c in extract_codes(body) if c not in ok_codes)
    return {"numbers": bad_n, "codes": bad_c}


def drop_unsupported_sentences(answer: str, bad: dict) -> tuple[str, int]:
    """Bỏ các câu/dòng trong phần nội dung chứa số hoặc mã không có căn cứ. Trả (văn bản mới, số câu đã bỏ). Mục Nguồn giữ nguyên."""
    body, src = split_sources(answer)
    bad_n, bad_c = set(bad.get("numbers", [])), set(bad.get("codes", []))
    dropped = 0
    out_lines = []
    for line in body.split("\n"):
        parts = re.split(r"(?<=[.!?;])\s+", line) if len(line) > 160 else [line]
        keep = []
        for p in parts:
            hit = (extract_numbers(p) & bad_n) or (extract_codes(p) & bad_c)
            if hit:
                dropped += 1
            else:
                keep.append(p)
        if keep:
            out_lines.append(" ".join(keep) if len(parts) > 1 else keep[0])
        elif not line.strip():
            out_lines.append(line)
    text = "\n".join(out_lines).strip()
    return (text + ("\n\n" + src.strip() if src.strip() else "")).strip(), dropped


# ------------------------------------------------------------------------------------------------ độ phủ trích dẫn
_BULLET = re.compile(r"^\s*(?:[-*•]+|\d{1,2}[.)])\s+")


def answer_items(text: str) -> list[str]:
    """Các "ý" trong phần nội dung (trước mục Nguồn): mỗi gạch đầu dòng/dòng là một ý, dòng dài tách theo câu; bỏ dòng dẫn nhập kết thúc bằng ":"
    và các dòng quá ngắn."""
    body, _ = split_sources(text)
    out: list[str] = []
    for line in body.split("\n"):
        s = _BULLET.sub("", line).strip()
        if len(s) < 15 or s.endswith(":"):
            continue
        parts = re.split(r"(?<=[.!?])\s+", s) if len(s) > 200 else [s]
        out += [x for x in parts if len(x) >= 15]
    return out


def citation_coverage(text: str) -> dict:
    """Tỉ lệ ý có ít nhất một trích dẫn [k] (chỉ ghi log/metric, KHÔNG dùng để sinh lại)."""
    items = answer_items(text)
    cited = [x for x in items if CITE_RE.search(x)]
    return {"coverage": round(len(cited) / len(items), 4) if items else 1.0, "n_items": len(items), "n_cited": len(cited),
            "uncited": [x[:120] for x in items if not CITE_RE.search(x)][:8]}


def uncited_numeric_items(text: str) -> list[str]:
    """Ý có con số / mã học phần nhưng KHÔNG có [k] (sinh lại nếu còn lượt)."""
    return [x[:120] for x in answer_items(text) if not CITE_RE.search(x) and (extract_numbers(x) or extract_codes(x))]


# ------------------------------------------------------------------------------------------------ quyết định v5_json_quote
def _norm_quote(s: str) -> str:
    import unicodedata
    return " ".join(unicodedata.normalize("NFC", s).split())


def quote_in_context(quote: str, passages: list[str]) -> bool:
    """trich_dan phải là chuỗi con NGUYÊN VĂN của một đoạn (sau NFC + gộp khoảng trắng). Chuỗi rỗng = không đạt."""
    q = _norm_quote(quote or "")
    return bool(q) and any(q in _norm_quote(p) for p in passages)


def parse_decision_json(text: str) -> dict | None:
    """Đúng 3 trường đúng kiểu; JSON lỗi/thiếu trường/sai kiểu -> None (không đoán)."""
    import json
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict) or not {"tra_loi_duoc", "trich_dan", "khac_theo_khoa"} <= set(d):
        return None
    if not (isinstance(d["tra_loi_duoc"], bool) and isinstance(d["khac_theo_khoa"], bool) and isinstance(d["trich_dan"], str)):
        return None
    return d


def _fuzzy_norm(s: str) -> str:
    """NFC, lowercase, bỏ dấu câu (thành khoảng trắng), gộp khoảng trắng."""
    import re
    import unicodedata
    s = unicodedata.normalize("NFC", s or "").lower()
    return " ".join(re.sub(r"[^\w\s]|_", " ", s).split())


def quote_match(quote: str, passages: list[str], mode: str = "exact", threshold: float = 90.0) -> dict:
    """Kiểm trích dẫn của v5_json_quote. exact: chuỗi con nguyên văn (NFC + gộp khoảng trắng).
    fuzzy: rapidfuzz.fuzz.partial_ratio(quote, nội dung từng chunk) >= threshold với ÍT NHẤT 1 chunk (sau chuẩn hóa NFC, lowercase, bỏ dấu câu);
    thêm chốt tất định: mọi số trong trích dẫn phải có trong chính chunk khớp nhất (lệch 1 chữ số vẫn đạt điểm cao nên không thể chỉ dựa vào điểm).
    Trả {ok, mode, score (cao nhất), chunk (số thứ tự [k] từ 1 của chunk điểm cao nhất), numbers_ok}."""
    if mode != "fuzzy":
        ok = quote_in_context(quote, passages)
        return {"ok": ok, "mode": "exact", "score": 100.0 if ok else 0.0, "chunk": None, "numbers_ok": None}
    import re
    from rapidfuzz import fuzz
    q = _fuzzy_norm(quote)
    if not q or not passages:
        return {"ok": False, "mode": "fuzzy", "score": 0.0, "chunk": None, "numbers_ok": None, "threshold": threshold}
    scores = [fuzz.partial_ratio(q, _fuzzy_norm(p)) for p in passages]
    best = max(range(len(scores)), key=lambda i: scores[i])
    nums = re.findall(r"\d+", q)
    ctx_nums = set(re.findall(r"\d+", _fuzzy_norm(passages[best])))
    numbers_ok = all(n in ctx_nums for n in nums)
    return {"ok": scores[best] >= threshold and numbers_ok, "mode": "fuzzy", "score": round(float(scores[best]), 1), "chunk": best + 1,
            "numbers_ok": numbers_ok, "threshold": threshold}
