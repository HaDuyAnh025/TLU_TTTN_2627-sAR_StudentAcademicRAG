"""Dữ liệu cá nhân: (1) vùng bảng danh sách cá nhân bị loại khỏi chunk (excluded_pii), (2) che email ngoài @thanglong.edu.vn tại chỗ.

Vùng bảng PII: bảng Markdown có header chứa "Họ và tên"/"Họ tên" VÀ ("Mã sinh viên" | "MSV" | "Mã SV" | "Cách thức liên hệ").
Phần tiếp nối của bảng đó ở trang sau (không còn header, cùng số cột, đứng liền sau) cũng thuộc vùng.
Loại vùng này KHÔNG làm dịch offset: chunk khác vẫn giữ nguyên char_start/char_end theo văn bản gốc (xem FilterResult.segs và Chunker.c1).
Che email: thay cả địa chỉ bằng '*' CÙNG ĐỘ DÀI nên không đổi offset.
"""
from __future__ import annotations

import re

from .tables.extract import SEP, split_row

HEAD_NAME = re.compile(r"họ\s*(?:và\s*)?tên", re.I)
HEAD_ID = re.compile(r"mã\s*sinh\s*viên|\bmsv\b|mã\s*sv|cách\s*thức\s*liên\s*hệ", re.I)
EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
KEEP_DOMAIN = "thanglong.edu.vn"
MASV = re.compile(r"(?<![A-Za-z0-9])A\d{5}(?!\d)")


def is_pii_header(line: str) -> bool:
    """Dòng header bảng: có ô ngắn là "Họ và tên" và ô ngắn khác là "Mã sinh viên"/MSV/"Cách thức liên hệ".
    Câu hướng dẫn dài (vd "Nội dung nộp: MSV Họ và tên ...") nằm trong một ô thì KHÔNG phải header."""
    if "|" not in line:
        return bool(HEAD_NAME.search(line) and HEAD_ID.search(line))
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    short = [c for c in cells if len(c) <= 40]
    return any(HEAD_NAME.search(c) for c in short) and any(HEAD_ID.search(c) for c in short)


def pii_table_regions(text: str) -> list[tuple[int, int]]:
    """Các khoảng [start, end) (theo `text`) của bảng danh sách cá nhân: từ đầu dòng header tới hết dòng cuối của bảng (không gồm "\\n" cuối)."""
    lines = text.split("\n")
    offs, p = [], 0
    for l in lines:
        offs.append(p)
        p += len(l) + 1
    out: list[tuple[int, int]] = []
    i, last_cols, last_end = 0, None, 0
    while i < len(lines):
        if not lines[i].lstrip().startswith("|"):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].lstrip().startswith("|"):
            j += 1
        has_sep = j - i >= 2 and SEP.match(lines[i + 1]) is not None
        start, end = offs[i], offs[j - 1] + len(lines[j - 1])
        if has_sep and is_pii_header(lines[i]):
            out.append((start, end))
            last_cols, last_end = len(split_row(lines[i])), end
        elif last_cols is not None and len(split_row(lines[i])) == last_cols and (
                (not has_sep and not text[last_end:start].strip())  # tiếp nối liền sau, không có header
                or any(MASV.search(l) for l in lines[i:j])):  # hoặc bảng cùng số cột có mã sinh viên (trang sau, dòng đầu bị nhận nhầm làm header)
            out.append((start, end))
            last_end = end
        i = j
    return out


def mask_emails(text: str) -> str:
    """Email không thuộc @thanglong.edu.vn -> chuỗi '*' cùng độ dài (không đổi offset)."""
    def rep(m: re.Match) -> str:
        return m.group(0) if m.group(0).lower().endswith("@" + KEEP_DOMAIN) else "*" * len(m.group(0))
    return EMAIL.sub(rep, text)


def complement(regions: list[tuple[int, int]], n: int) -> list[tuple[int, int]]:
    """Các đoạn [a, b) của văn bản dài n nằm NGOÀI các vùng đã cho."""
    out, pos = [], 0
    for s, e in sorted(regions):
        if s > pos:
            out.append((pos, s))
        pos = max(pos, e)
    if pos < n:
        out.append((pos, n))
    return out
