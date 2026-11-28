"""Phát hiện trang "rác" (OCR ra chuỗi ký tự vô nghĩa) theo từng trang của văn bản đã ghép (clean/ + table_vlm/).

Một trang bị coi là rác khi thỏa ÍT NHẤT `MIN_CONDITIONS` điều kiện:
  c1: tỉ lệ token dài 1 ký tự > 0.5                       (token = chuỗi \\w+, bỏ ký tự phân cách "|" và dấu câu)
  c2: tỉ lệ ký tự chữ (Unicode, gồm chữ có dấu và a-z) trên tổng ký tự không phải khoảng trắng < 0.5
  c3: tỉ lệ token chữ có trong từ điển < 0.3               (từ điển = pyvi/models/words.txt, tách cả âm tiết; token chữ = dài ≥ 2, có chữ cái, không có chữ số; không có token chữ nào thì tỉ lệ = 0)
  c4: trang < 150 ký tự và không có từ nào dài >= 4 chữ cái
Chốt an toàn: trang có dòng khớp "Điều N" hoặc có bảng Markdown hợp lệ (header + dòng phân cách + mọi dòng cùng số cột) KHÔNG BAO GIỜ là rác.
Chỉ số phụ `ti_le_chu_so` (chữ số / ký tự không phải khoảng trắng) giúp nhận ra trang bảng số liệu bị bắt nhầm.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

MIN_CONDITIONS = 2
T_SINGLE = 0.5
T_LETTER = 0.5
T_DICT = 0.3
SHORT_CHARS = 150
RE_TOKEN = re.compile(r"\w+", re.UNICODE)
RE_WORD4 = re.compile(r"[^\W\d_]{4,}")
RE_DIEU = re.compile(r"Điều\s+\d+")
RE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_DICT: set[str] | None = None


def vi_dictionary() -> set[str]:
    """Từ điển pyvi (words.txt): các từ và từng âm tiết, chữ thường."""
    global _DICT
    if _DICT is None:
        import pyvi

        path = os.path.join(os.path.dirname(pyvi.__file__), "models", "words.txt")
        words = set()
        for line in open(path, encoding="utf-8").read().split("\n"):
            line = line.strip().lower()
            if line:
                words.add(line)
                words.update(line.replace("_", " ").split())
        _DICT = words
    return _DICT


def _cells(line: str) -> int:
    s = line.strip()
    s = s[1:] if s.startswith("|") else s
    s = s[:-1] if s.endswith("|") else s
    return len(re.split(r"(?<!\\)\|", s))


def has_valid_table(text: str) -> bool:
    """Có ít nhất một bảng Markdown hợp lệ: dòng header, dòng phân cách `|---|`, mọi dòng cùng số cột."""
    lines = text.split(chr(10))
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("|"):
            j = i
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                j += 1
            blk = lines[i:j]
            if len(blk) >= 3 and RE_SEP.match(blk[1]) and len({_cells(l) for k, l in enumerate(blk) if k != 1}) == 1 and _cells(blk[1]) == _cells(blk[0]):
                return True
            i = j
        else:
            i += 1
    return False


def keep_reason(text: str) -> str | None:
    """Chốt an toàn: lý do trang KHÔNG bao giờ bị coi là rác ("dieu" | "bang"), None nếu không có."""
    if RE_DIEU.search(text):
        return "dieu"
    return "bang" if has_valid_table(text) else None


@dataclass
class PageQuality:
    n_chars: int
    n_tokens: int
    single_ratio: float | None
    letter_ratio: float | None
    dict_ratio: float | None
    digit_ratio: float | None
    c1: bool
    c2: bool
    c3: bool
    c4: bool
    giu_lai: str | None = None  # lý do chốt an toàn giữ lại (dieu | bang)

    @property
    def n_cond(self) -> int:
        return int(self.c1) + int(self.c2) + int(self.c3) + int(self.c4)

    @property
    def raw_garbage(self) -> bool:
        """Thỏa >= MIN_CONDITIONS điều kiện (chưa tính chốt an toàn)."""
        return self.n_cond >= MIN_CONDITIONS

    @property
    def is_garbage(self) -> bool:
        return self.raw_garbage and self.giu_lai is None


def page_quality(text: str, dictionary: set[str] | None = None) -> PageQuality:
    dictionary = dictionary if dictionary is not None else vi_dictionary()
    nonspace = [c for c in text if not c.isspace()]
    toks = RE_TOKEN.findall(text)
    alpha = [t for t in toks if len(t) >= 2 and any(c.isalpha() for c in t) and not any(c.isdigit() for c in t)]  # chữ đơn (a, e, i, o...) không tính: có trong từ điển nhưng không chứng tỏ là chữ thật
    single = sum(1 for t in toks if len(t) == 1) / len(toks) if toks else None
    letters = sum(1 for c in nonspace if c.isalpha()) / len(nonspace) if nonspace else None
    digits = sum(1 for c in nonspace if c.isdigit()) / len(nonspace) if nonspace else None
    dr = (sum(1 for t in alpha if t.lower() in dictionary) / len(alpha)) if alpha else 0.0
    return PageQuality(
        n_chars=len(text), n_tokens=len(toks), single_ratio=single, letter_ratio=letters, dict_ratio=dr, digit_ratio=digits,
        c1=single is not None and single > T_SINGLE, c2=letters is not None and letters < T_LETTER, c3=dr < T_DICT,
        c4=len(text) < SHORT_CHARS and not RE_WORD4.search(text), giu_lai=keep_reason(text))
