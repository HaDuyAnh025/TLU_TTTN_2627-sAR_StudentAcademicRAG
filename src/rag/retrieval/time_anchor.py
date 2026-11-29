"""Mốc thời gian trong câu hỏi (năm học, học kỳ + nhóm, tháng/năm, ngày) -> boost RRF cho chunk có tiêu đề / ngày văn bản khớp mốc.

KHÔNG lọc cứng: chỉ nhân điểm RRF với hệ số cố định (configs/retrieval.yaml: time_boost.factor, mặc định 1.2, đặt trước, không dò).
Chunk được boost khi ÍT NHẤT MỘT mốc của câu hỏi khớp tiêu đề (title / doc_heading) hoặc ngày văn bản (issued_date / posted_date).
"""
from __future__ import annotations

import re
import unicodedata

from rag.retrieval import normalize as N

NHOM_RE = re.compile(r"nhóm\s*(\d)")
NGAY_TEXT_RE = re.compile(r"ngày\s*(\d{1,2})\s*tháng\s*(\d{1,2})(?:\s*năm\s*(\d{4}))?")
NGAY_SLASH_RE = re.compile(r"(?<![\d/])(\d{1,2})[/\-.](\d{1,2})(?:[/\-.](\d{4}))?(?![\d/])")
THANG_TEXT_RE = re.compile(r"tháng\s*(\d{1,2})(?:\s*(?:[/\-]|năm)\s*(\d{4}))?")
THANG_SLASH_RE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{4})(?![\d/])")


def _valid_dm(d: int, m: int) -> bool:
    return 1 <= d <= 31 and 1 <= m <= 12


def extract(text: str) -> dict:
    """{'nam_hoc': (a, b) | None, 'hoc_ky': [hk...], 'nhom': [n...], 'thang_nam': [(m, y|None)], 'ngay': [(d, m, y|None)]}; rỗng = không có mốc."""
    t = N.prep(text)
    nh = N.find_nam_hoc(text)
    ngay: list[tuple] = []
    for rx in (NGAY_TEXT_RE, NGAY_SLASH_RE):
        for m in rx.finditer(t):
            d, mo = int(m.group(1)), int(m.group(2))
            y = int(m.group(3)) if m.group(3) else None
            if _valid_dm(d, mo) and (d, mo, y) not in ngay:
                ngay.append((d, mo, y))
    thang: list[tuple] = []
    for m in THANG_TEXT_RE.finditer(t):
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            thang.append((mo, int(m.group(2)) if m.group(2) else None))
    for m in THANG_SLASH_RE.finditer(t):
        mo = int(m.group(1))
        if 1 <= mo <= 12 and (mo, int(m.group(2))) not in thang:
            thang.append((mo, int(m.group(2))))
    return {"nam_hoc": nh[0] if nh else None, "hoc_ky": list(dict.fromkeys(N.find_hoc_ky(text))),
            "nhom": list(dict.fromkeys(int(x) for x in NHOM_RE.findall(t))), "thang_nam": thang, "ngay": ngay}


def has_anchor(a: dict) -> bool:
    return bool(a["nam_hoc"] or a["hoc_ky"] or a["nhom"] or a["thang_nam"] or a["ngay"])


def _date_parts(s: str | None) -> tuple[int, int, int] | None:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def matches(a: dict, payload: dict) -> bool:
    """Có ít nhất một mốc của câu hỏi khớp tiêu đề/ngày văn bản của chunk."""
    title = N.prep(" ".join(str(payload.get(k) or "") for k in ("title", "doc_heading")))
    if a["nam_hoc"]:
        x, y = a["nam_hoc"]
        if re.search(rf"(?<!\d){x}\s*[-–—/]\s*{y}(?!\d)", title):
            return True
    if a["hoc_ky"] and any(h in N.find_hoc_ky(title) for h in a["hoc_ky"]):
        return True
    if a["nhom"] and any(re.search(rf"nhóm\s*{n}(?!\d)", title) for n in a["nhom"]):
        return True
    dates = [d for d in (_date_parts(payload.get("issued_date")), _date_parts(payload.get("posted_date"))) if d]
    for mo, y in a["thang_nam"]:
        if any(dm == mo and (y is None or dy == y) for dy, dm, _ in dates) or re.search(rf"tháng\s*0?{mo}(?!\d)", title):
            return True
    for d, mo, y in a["ngay"]:
        if any(dd == d and dm == mo and (y is None or dy == y) for dy, dm, dd in dates):
            return True
        if re.search(rf"(?<![\d/])0?{d}/0?{mo}(?![\d/])", title):
            return True
    return False


def boost(ranked: list[dict], a: dict, factor: float, key: str = "rrf") -> tuple[list[dict], int]:
    """Nhân điểm `key` của chunk khớp mốc với `factor`, sắp lại giảm dần (ổn định). Trả (ranked mới, số chunk được boost)."""
    if not has_anchor(a) or factor == 1.0:
        return ranked, 0
    out, n = [], 0
    for c in ranked:
        if matches(a, c.get("payload") or {}):
            c = {**c, key: c[key] * factor, "time_boost": factor}
            n += 1
        out.append(c)
    out.sort(key=lambda c: -c[key])
    return out, n


_ = unicodedata  # (giữ import cho prep)
