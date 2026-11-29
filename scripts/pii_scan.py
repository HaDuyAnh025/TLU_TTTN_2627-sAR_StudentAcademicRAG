"""Quét dữ liệu cá nhân trong các tài liệu in_scope=true (văn bản đã ghép: clean/ + table_vlm/ + fixes, bỏ trang rác). CHỈ ĐỌC; ghi data/processed/pii_scan.csv.

Loại dữ liệu:
  sdt_ca_nhan          số di động (0[35789]xxxxxxxx, +84…) kèm tên người / chức danh cá nhân ngay cạnh
  sdt_phong_ban        số bàn (02x…) hoặc số di động đứng cạnh tên đơn vị (Phòng/Ban/Khoa/Trung tâm/Hotline…) và không có tên người
  sdt_di_dong_chua_ro  số di động không đủ ngữ cảnh để phân loại (cần người xem)
  email_ca_nhan        email KHÔNG thuộc @thanglong.edu.vn
  email_thanglong      email @thanglong.edu.vn (phòng ban / cán bộ; giữ được)
  ma_sv_kem_ho_ten     mã sinh viên A\\d{5} cùng dòng với họ tên
  ma_sv_khong_ho_ten   mã sinh viên không thấy họ tên trên dòng
  bang_ho_ten_ma_sv_sdt_ngay_sinh  bảng có cột Họ tên + (Mã SV | SĐT | Ngày sinh): số bảng (Markdown) hoặc số dòng tiêu đề (trang OCR)
Ví dụ đã che: số điện thoại giữ 4 số đầu, email giữ 2 ký tự đầu, mã SV A*****, cụm tên người thành ***.
"""
from __future__ import annotations

import csv
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.chunking.loader import iter_documents  # noqa: E402
from rag.chunking.metadata import load_doc_metas  # noqa: E402
from rag.chunking.tables.normalize import tables_in  # noqa: E402
from rag.config import chunking_config  # noqa: E402

PHONE = re.compile(r"(?<![\d.])(?:\+?84|0)[\s.\-]?(?:[35789])(?:[\s.\-]?\d){8}(?!\d)")  # di động VN
LANDLINE = re.compile(r"(?<![\d.])0[\s.\-]?2\d(?:[\s.\-]?\d){8,9}(?!\d)")  # số bàn 02x
EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
MASV = re.compile(r"(?<![A-Za-z0-9])A\d{5}(?!\d)")
CAP = r"[A-ZÀ-Ỹ][A-Za-zÀ-ỹ]*"
NAME = re.compile(rf"(?<![\wÀ-ỹ])(?:{CAP}\s+){{1,4}}{CAP}(?![\wÀ-ỹ])")  # 2–5 từ viết hoa liên tiếp
DEPT = re.compile(r"Phòng|Ban\b|Khoa\b|Trung tâm|Văn phòng|Bộ môn|Hotline|Tổng đài|Tuyển sinh|Tư vấn|Thư viện|Viện\b|Hội đồng|Đoàn|Tel\b|ĐT\b|Điện thoại|Liên hệ", re.I)
PERSON_ROLE = re.compile(r"\b(?:ThS|Ths|TS|PGS|GS|Cô|Thầy|Ông|Bà|Mr|Ms|Mrs|CVHT|GVHD|Giảng viên|Chuyên viên|Cán bộ|Cố vấn)\b\.?")
SKIP_NAME = {"Phòng", "Ban", "Khoa", "Trường", "Đại", "Học", "Thăng", "Long", "Hà", "Nội", "Việt", "Nam", "Bộ", "Giáo", "Dục", "Đào", "Tạo", "Quyết", "Định", "Thông", "Báo",
             "Sinh", "Viên", "Mã", "Số", "Họ", "Tên", "Ngày", "Điện", "Thoại", "Liên", "Hệ", "Trung", "Tâm", "Chương", "Trình", "Điều", "Khoản"}
HEAD_NAME = re.compile(r"họ\s*(?:và\s*)?tên", re.I)
HEAD_OTHER = re.compile(r"mã\s*(?:sv|sinh\s*viên|số)|msv|sđt|số\s*điện\s*thoại|điện\s*thoại|ngày\s*sinh", re.I)


def has_person_name(s: str) -> bool:
    for m in NAME.finditer(s):
        words = m.group(0).split()
        if len(words) >= 2 and sum(1 for w in words if w not in SKIP_NAME) >= 2:
            return True
    return False


def mask_names(s: str) -> str:
    def rep(m: re.Match) -> str:
        words = m.group(0).split()
        return "***" if sum(1 for w in words if w not in SKIP_NAME) >= 2 else m.group(0)
    return NAME.sub(rep, s)


def mask(s: str, names: bool) -> str:
    s = PHONE.sub(lambda m: re.sub(r"\D", "", m.group(0))[:4] + "***", s)
    s = LANDLINE.sub(lambda m: re.sub(r"\D", "", m.group(0))[:4] + "***", s)
    s = EMAIL.sub(lambda m: m.group(0)[:2] + "***@" + m.group(0).split("@", 1)[1], s)
    s = MASV.sub("A*****", s)
    return mask_names(s) if names else s


def line_around(text: str, a: int, b: int) -> str:
    s, e = text.rfind("\n", 0, a) + 1, text.find("\n", b)
    return text[s:(len(text) if e < 0 else e)]


def scan_doc(text: str) -> dict[str, list[str]]:
    """loại -> danh sách dòng chứa dữ liệu (để đếm và lấy ví dụ)."""
    out: dict[str, list[str]] = defaultdict(list)
    for m in PHONE.finditer(text):
        line = line_around(text, m.start(), m.end())
        ctx = text[max(0, m.start() - 80):m.end() + 40]
        personal = has_person_name(mask_names_free(line, m.group(0))) or PERSON_ROLE.search(ctx)
        dept = DEPT.search(ctx)
        out["sdt_ca_nhan" if personal else ("sdt_phong_ban" if dept else "sdt_di_dong_chua_ro")].append(line)
    for m in LANDLINE.finditer(text):
        out["sdt_phong_ban"].append(line_around(text, m.start(), m.end()))
    for m in EMAIL.finditer(text):
        out["email_thanglong" if m.group(0).lower().endswith("@thanglong.edu.vn") else "email_ca_nhan"].append(line_around(text, m.start(), m.end()))
    for m in MASV.finditer(text):
        line = line_around(text, m.start(), m.end())
        out["ma_sv_kem_ho_ten" if has_person_name(MASV.sub(" ", line)) else "ma_sv_khong_ho_ten"].append(line)
    for t in tables_in(text, 0, len(text)):
        hdr = " | ".join(t.header)
        if HEAD_NAME.search(hdr) and HEAD_OTHER.search(hdr):
            out["bang_ho_ten_ma_sv_sdt_ngay_sinh"].append(f"[bảng {len(t.rows)} dòng] {hdr[:100]}")
    for line in text.split("\n"):  # trang OCR: không có bảng Markdown, nhận theo dòng tiêu đề
        st = line.strip()
        if not st.startswith("|") and HEAD_NAME.search(st) and HEAD_OTHER.search(st) and len(st) < 200 and (st.upper().startswith("STT") or st.count("|") >= 2):
            out["bang_ho_ten_ma_sv_sdt_ngay_sinh"].append(f"[dòng tiêu đề OCR] {line.strip()[:100]}")
    return out


def mask_names_free(line: str, phone: str) -> str:
    """Dòng bỏ số điện thoại và các từ chỉ đơn vị, để kiểm tra có tên người hay không."""
    return line.replace(phone, " ")


def main() -> None:
    cfg = chunking_config()
    P = cfg["paths"]
    metas = load_doc_metas(P["doc_meta"], P["manifest"])
    rows = []
    for doc in iter_documents(P["clean_dir"], None, P["table_vlm_dir"], fixes_path=P["table_vlm_fixes"], drop_garbage=True):
        m = metas.get(doc.doc_id)
        if m is None or m.trung_voi or not m.in_scope:
            continue
        found = scan_doc(doc.text)
        for kind, lines in found.items():
            ex = lines[0].strip()
            ex = mask(ex, names=kind in ("ma_sv_kem_ho_ten", "ma_sv_khong_ho_ten", "sdt_ca_nhan", "bang_ho_ten_ma_sv_sdt_ngay_sinh") and "[" not in ex[:2])
            rows.append({"doc_id": doc.doc_id, "title": m.title, "doc_type": m.doc_type, "loai_du_lieu": kind, "so_lan": len(lines), "vi_du_da_che": ex[:200]})
    out = P["out_dir"] / "pii_scan.csv"
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["doc_id", "title", "doc_type", "loai_du_lieu", "so_lan", "vi_du_da_che"])
        w.writeheader()
        w.writerows(rows)
    c = Counter()
    for r in rows:
        c[r["loai_du_lieu"]] += r["so_lan"]
    print(f"{len(rows)} dòng -> {out}")
    for k, v in c.most_common():
        print(f"  {k:36s} {v:6d} lần trong {sum(1 for r in rows if r['loai_du_lieu'] == k)} tài liệu")


if __name__ == "__main__":
    main()
