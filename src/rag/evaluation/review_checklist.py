"""Xuất danh sách câu cần duyệt kèm yêu cầu kiểm tra riêng từng câu (data/eval/review_checklist.xlsx + .md).

Chỉ ĐỌC questions.jsonl và doc_meta; KHÔNG đổi review.status. Quyết định vẫn nhập trong UI (scripts/review_testset.py).
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

import yaml

from rag.config import ROOT
from rag.evaluation import testset as T
from rag.evaluation import testset_gen as G
from rag.evaluation.testset_ui import REJECT_REASONS
from rag.retrieval import normalize as N

DECISIONS = ["Chấp nhận", "Sửa", "Loại", "Không chắc"]
BUOI_OF = {"quy_che": 1, "ctdt": 2, "hoc_phi": 2, "hoc_bong": 2, "quy_trinh": 2, "thong_bao": 2, "ke_hoach": 3, "lich_thi": 3, "tkb": 3, "ngoai_pham_vi": 3}
ORDER = ["quy_che", "ctdt", "hoc_phi", "hoc_bong", "quy_trinh", "thong_bao", "ke_hoach", "lich_thi", "tkb", "ngoai_pham_vi"]
DEICTIC = re.compile(r"(?<!\w)(quy chế này|quyết định này|văn bản này|thông báo này|tài liệu này|nêu trên|văn bản trên"
    r"|(?:trong|theo|của|ở) (?:danh mục|bảng|khung chương trình|chương trình|kế hoạch|danh sách|lịch|biểu|phụ lục|mục|điều|khoản) này)(?!\w)", re.I)
MOC_TYPES = ("lich_thi", "tkb", "ke_hoach", "hoc_phi")
COLS = ["buoi", "stt", "id", "doc_type", "type", "expected_behavior", "khoa", "cau_hoi", "cau_tra_loi_tham_chieu", "ten_van_ban", "phien_ban",
        "trich_doan_span", "ngu_canh", "lexical_overlap", "co", "CAN_KIEM_TRA", "khac_that", "doan_khac_nhau", "quyet_dinh", "ghi_chu"]
KINDS = {"deictic": "Sửa: nêu rõ tên văn bản/ngành", "thieu_moc": "Thêm mốc (học kỳ/năm học/khóa/ngành)", "phien_ban": "Kiểm span đúng phiên bản",
         "ten_rieng": "Kiểm tên riêng", "vlm": "Đối chiếu bảng VLM", "so_khong_co": "Số trong đáp án không thấy trong span",
         "refuse": "Chạy thử retrieval (ngoài phạm vi)", "ask_clarify": "Xác nhận khác biệt giữa phiên bản", "overlap": "Trùng từ cao",
         "span_du": "Span đủ trả lời? Số liệu khớp nguyên văn?"}


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "").replace("đ", "d").replace("Đ", "D")
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()


def _nganh_names() -> list[str]:
    p = ROOT / "configs" / "nganh.yaml"
    if not p.exists():
        return []
    return sorted({n["ten"] for n in yaml.safe_load(p.read_text(encoding="utf-8"))["nganh"]}, key=len, reverse=True)


UNIT_RE = re.compile(r"(?:Phòng|Khoa|Trung tâm|Ban|Viện|Bộ|Hội đồng|Văn phòng|Cổng|Thư viện)(?:\s+(?:[A-ZĐ]\w*|và|của|thông|tin|sinh|viên))+")
SCHOOL_RE = re.compile(r"Trường\s+Đại\s+học(?:\s+Thăng\s+Long)?|Đại\s+học\s+Thăng\s+Long|Thăng\s+Long", re.I)
QUOTED_RE = re.compile(r"[“\"'‘][^”\"'’]{1,80}[”\"'’]")


def name_candidates(question: str, nganh: list[str]) -> list[str]:
    """Cụm viết hoa nghi là tên người, sau khi bỏ: Trường Đại học…, tên ngành (nganh.yaml), tên đơn vị, tên học phần trong ngoặc kép."""
    t = question
    for n in nganh:
        t = re.sub(re.escape(n), " ", t, flags=re.I)
    for rx in (SCHOOL_RE, UNIT_RE, QUOTED_RE):
        t = rx.sub(" ", t)
    return [m.group(0) for m in G.NAME_RE.finditer(t) if not any(x.lower() in m.group(0).lower() for x in G.SAFE_NAMES)]


def _norm_cmp(s: str) -> str:
    """Chuẩn hóa để so nội dung: chữ thường, bỏ dấu câu, bỏ số 0 đứng đầu, gộp khoảng trắng."""
    s = unicodedata.normalize("NFC", s).lower().replace("kì", "kỳ").replace("kí", "ký")
    s = re.sub(r"[^\w\s]|_", " ", s)
    s = re.sub(r"\b0+(\d)", r"\1", s)
    return " ".join(s.split())


def version_diff(q: dict, versions: dict[str, str]) -> tuple[bool, str]:
    """(khác thật?, đoạn khác nhau của từng cặp phiên bản) từ các span của câu ask_clarify."""
    import difflib
    from itertools import combinations
    name = {d: y for y, d in versions.items()}
    parts = [(name.get(e["doc_id"], e["doc_id"][-6:]), _norm_cmp(e["quote"])) for e in q.get("expected") or []]
    diffs, differ = [], False
    for (la, a), (lb, b) in combinations(parts, 2):
        if a == b:
            diffs.append(f"{la} = {lb}: giống nhau sau chuẩn hóa")
            continue
        differ = True
        wa, wb = a.split(), b.split()
        segs = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, wa, wb, autojunk=False).get_opcodes():
            if tag != "equal":
                segs.append(f"[{la}] '{' '.join(wa[i1:i2])[:120]}' ↔ [{lb}] '{' '.join(wb[j1:j2])[:120]}'")
        diffs.append(f"{la} vs {lb}: " + " | ".join(segs[:6]) + (f" (+{len(segs) - 6} chỗ)" if len(segs) > 6 else ""))
    return differ, "\n".join(diffs)


def span_context(e: dict, pad: int = 300) -> tuple[str, bool]:
    """300 ký tự trước + span (đặt trong 【】) + 300 ký tự sau; span bảng kèm dòng header của bảng."""
    try:
        t = T.load_doc_text(e["doc_id"])
    except OSError:
        return e["quote"], False
    s0, e0 = e["char_start"], e["char_end"]
    body = f"{t[max(0, s0 - pad):s0]}【{t[s0:e0]}】{t[e0:e0 + pad]}"
    is_table = t[s0:e0].lstrip().startswith("|")
    if is_table:
        before = t[:s0].split(chr(10))[:-1]                 # các dòng đứng trước dòng chứa span
        k = len(before)
        while k > 0 and before[k - 1].lstrip().startswith("|"):
            k -= 1
        hdr = before[k] if k < len(before) else ""         # dòng đầu của bảng chứa span
        if hdr:
            body = f"[Header bảng] {hdr}" + chr(10) + body
    return body, is_table


def doc_label(meta: dict, doc_id: str) -> tuple[str, str]:
    m = meta.get(doc_id, {})
    ver = f"khóa {m.get('khoa_tu') or '≤'}–{m.get('khoa_den') or '≥'}, {m.get('status', '')}, {m.get('issued_date') or 'không rõ ngày'}"
    return (m.get("title") or m.get("doc_heading") or doc_id), ver


def khoa_matches(meta: dict, doc_id: str, khoa: int) -> bool:
    m = meta.get(doc_id, {})
    tu, den = m.get("khoa_tu"), m.get("khoa_den")
    return (tu is None or khoa >= tu) and (den is None or khoa <= den)


def _version_name(year: str) -> str:
    return f"Quy chế {year}"


def _span_page(doc_id: str, pos: int) -> int | None:
    p = T.DOCS_DIR / f"{doc_id}.pages.json"
    if not p.exists():
        return None
    for x in json.loads(p.read_text(encoding="utf-8")):
        if x["start"] <= pos <= x["end"]:
            return x["page"]
    return None


def _doc_marks(m: dict, nganh: list[str]) -> dict:
    text = f"{m.get('title') or ''} {m.get('doc_heading') or ''}"
    hk, nh, kh = N.find_hoc_ky(text), N.find_nam_hoc(text), N.find_khoa(text)
    ng = m.get("nganh")
    if not ng:
        f = _fold(text)
        ng = next((n for n in nganh if _fold(n) in f), None)
    return {"hoc_ky": hk[0] if hk else None, "nam_hoc": f"{nh[0][0]}-{nh[0][1]}" if nh else None, "khoa": kh[0] if kh else None, "nganh": ng}


HK_NAME = {"hk1": "học kỳ I", "hk2": "học kỳ II", "hk3": "học kỳ III", "hkphu": "học kỳ phụ", "hkhe": "học kỳ hè"}


def checks_for(q: dict, meta: dict, versions: dict[str, str], nganh: list[str]) -> tuple[list[tuple[str, str]], str, str]:
    """Trả ([(loại, nội dung)], ten_van_ban, phien_ban)."""
    out: list[tuple[str, str]] = []
    ex = q.get("expected") or []
    beh = q["expected_behavior"]
    title, ver = doc_label(meta, ex[0]["doc_id"]) if ex else ("", "")
    quotes = " ".join(e["quote"] for e in ex)
    m = DEICTIC.search(q["question"])
    if m:
        out.append(("deictic", f"Sửa: nêu rõ tên văn bản/ngành thay cho '{m.group(1)}'"))
    if ex and q["doc_type"] in MOC_TYPES:
        dm = _doc_marks(meta.get(ex[0]["doc_id"], {}), nganh)
        qt, ctx = q["question"], q.get("user_ctx") or {}
        miss = []
        if dm["hoc_ky"] and not N.find_hoc_ky(qt):
            miss.append(HK_NAME.get(dm["hoc_ky"], dm["hoc_ky"]))
        if dm["nam_hoc"] and not N.find_nam_hoc(qt):
            miss.append(f"năm học {dm['nam_hoc']}")
        if dm["khoa"] and not N.find_khoa(qt) and not ctx.get("khoa"):
            miss.append(f"khóa {dm['khoa']}")
        if dm["nganh"] and _fold(dm["nganh"]) not in _fold(qt):
            miss.append(f"ngành {dm['nganh']}")
        if miss:
            out.append(("thieu_moc", "Thêm mốc: " + ", ".join(miss)))
    k = (q.get("user_ctx") or {}).get("khoa")
    if k and ex:
        want_year = G.version_of_khoa(int(k)) if any(e["doc_id"] in versions.values() for e in ex) or q["doc_type"] == "quy_che" else None
        ok = all(khoa_matches(meta, e["doc_id"], int(k)) for e in ex)
        have = []
        for e in ex:
            y = next((yy for yy, d in versions.items() if d == e["doc_id"]), None)
            have.append(_version_name(y) if y else f"{doc_label(meta, e['doc_id'])[0][:50]} ({doc_label(meta, e['doc_id'])[1].split(',')[0]})")
        exp = _version_name(want_year) if want_year else f"tài liệu áp dụng khóa {k}"
        out.append(("phien_ban", f"Kiểm span đúng phiên bản: khóa {k} → {exp}; span hiện thuộc {' + '.join(dict.fromkeys(have))}: {'ĐÚNG' if ok else 'SAI'}"))
    if "co_the_co_ten_rieng" in q.get("flags", []):
        cand = name_candidates(q["question"], nganh)
        if cand:
            out.append(("ten_rieng", f"Kiểm tên riêng: '{'; '.join(cand)}' — giữ nếu là ngành/trường/đơn vị, loại nếu là người"))
    if "ctdt_vlm" in q.get("flags", []) and ex:
        pg = sorted({_span_page(e["doc_id"], e["char_start"]) for e in ex} - {None})
        out.append(("vlm", f"Đối chiếu số tín chỉ/mã môn/tiên quyết với bảng (trang {', '.join(map(str, pg)) or '?'})"))
    if beh == "answer" and ex:
        nums = [x for x in re.findall(r"\d+(?:[.,]\d+)*", q.get("answer_ref", "")) if x not in quotes]
        for x in dict.fromkeys(nums):
            out.append(("so_khong_co", f"Số '{x}' không thấy trong span"))
    if beh == "refuse":
        out.append(("refuse", "Chạy thử retrieval trong UI; xác nhận kho không có câu trả lời"))
    if beh == "ask_clarify_or_multi_version":
        differ, detail = version_diff(q, versions)
        out.append(("ask_clarify", f"Xác nhận nội dung khác nhau giữa các phiên bản: khac_that={'có' if differ else 'không'}"
                    + ("" if differ else " (giống nhau sau chuẩn hóa → cân nhắc Loại)")))
    if (q.get("lexical_overlap") or 0) > 0.6:
        out.append(("overlap", f"Trùng từ cao ({q['lexical_overlap']}): cân nhắc diễn đạt lại"))
    if beh == "answer":
        out.append(("span_du", "Span đủ trả lời? Số liệu khớp nguyên văn?"))
    return out, title, ver


def buoi_of(q: dict) -> int:
    if q["expected_behavior"] == "ask_clarify_or_multi_version":
        return 1
    return BUOI_OF.get(q["doc_type"], 2)


def build_rows(questions: list[dict], meta: dict, statuses=("pending", "unsure")) -> list[dict]:
    versions = G.quy_che_versions(meta)
    nganh = _nganh_names()
    rows = []
    for q in questions:
        if q["review"]["status"] not in statuses:
            continue
        chk, title, ver = checks_for(q, meta, versions, nganh)
        ex = q.get("expected") or []
        span = "\n---\n".join(e["quote"] for e in ex)
        ctxs = [span_context(e) for e in ex]
        ngu = "\n=====\n".join(c for c, _ in ctxs)
        if len(ngu) > 32000:
            ngu = ngu[:32000] + "\n[...cắt vì giới hạn ô Excel]"
        did = ex[0]["doc_id"] if ex else f"zz_{q.get('oos_kind', '')}"
        differ, detail = version_diff(q, versions) if q["expected_behavior"] == "ask_clarify_or_multi_version" else (None, "")
        flags = [f for f in q.get("flags", []) if f != "co_the_co_ten_rieng" or any(k == "ten_rieng" for k, _ in chk)]
        rows.append({"buoi": buoi_of(q), "id": q["id"], "doc_type": q["doc_type"], "type": q["type"], "expected_behavior": q["expected_behavior"],
                     "khoa": (q.get("user_ctx") or {}).get("khoa", ""), "cau_hoi": q["question"], "cau_tra_loi_tham_chieu": q.get("answer_ref", ""),
                     "ten_van_ban": title, "phien_ban": ver, "trich_doan_span": span, "ngu_canh": ngu,
                     "lexical_overlap": q.get("lexical_overlap"), "co": ", ".join(flags), "CAN_KIEM_TRA": "; ".join(c for _, c in chk),
                     "khac_that": "" if differ is None else ("có" if differ else "không"), "doan_khac_nhau": detail,
                     "quyet_dinh": "", "ghi_chu": "", "_kinds": [k for k, _ in chk], "_doc": did, "_nspan": len(ex), "_table": any(t for _, t in ctxs),
                     "_spanlen": len(span), "_flag_old": "co_the_co_ten_rieng" in q.get("flags", []),
                     "_deictic_old": bool(re.search(r"(?<!\w)(nêu trên|này|trên|văn bản|tài liệu|quyết định)(?!\w)", q["question"], re.I)),
                     "_vlm": 0 if "ctdt_vlm" in q.get("flags", []) else 1})
    rows.sort(key=lambda r: (r["buoi"], ORDER.index(r["doc_type"]) if r["doc_type"] in ORDER else 99 if r["buoi"] != 1 else 0, r["_vlm"] if r["doc_type"] == "ctdt" else 0,
                             r["_doc"], r["id"]))
    n: Counter = Counter()
    for r in rows:
        n[r["buoi"]] += 1
        r["stt"] = n[r["buoi"]]
    return rows


HUONG_DAN = [
    ("5 bước duyệt mỗi câu", [
        "1. Đọc câu hỏi: tự đứng được (không cần xem tài liệu mới hiểu), giống cách sinh viên thật hỏi, không có tên người thật.",
        "2. Đọc cột CAN_KIEM_TRA của câu đó và làm từng yêu cầu.",
        "3. Mở câu trong UI (python scripts/review_testset.py --reviewer \"Tên bạn\"), đối chiếu trích đoạn span với văn bản gốc: span đủ trả lời, số liệu khớp nguyên văn.",
        "4. Câu phụ thuộc khóa: kiểm khóa trong user_ctx khớp phiên bản của span.",
        "5. Ra quyết định trong UI (cột quyet_dinh ở file này chỉ để ghi nháp khi lên kế hoạch)."]),
    ("Ý nghĩa quyết định", [
        "Chấp nhận (A): câu và span đúng, giữ nguyên → accepted.",
        "Sửa (E): sửa câu hỏi/đáp án/loại/khóa hoặc chọn lại span bằng chuột rồi lưu → edited.",
        "Loại (R): câu không dùng được, phải chọn lý do → rejected.",
        "Không chắc (U): chưa quyết được, ghi chú và hỏi người khác; câu vẫn nằm trong hàng đợi chưa duyệt."]),
    ("Lý do loại", [f"{k}: {v}" for k, v in REJECT_REASONS.items()]),
    ("Lưu ý", ["File này chỉ để đọc và lên kế hoạch; quyết định nhập trong UI để cập nhật questions.jsonl."])]


def summary(rows: list[dict]) -> dict:
    piv = Counter((r["buoi"], r["doc_type"], r["expected_behavior"]) for r in rows)
    kinds = Counter(k for r in rows for k in set(r["_kinds"]))
    return {"by_buoi": Counter(r["buoi"] for r in rows), "pivot": piv, "kinds": kinds}


def write_md(rows: list[dict], path: Path) -> None:
    esc = lambda v: str("" if v is None else v).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    s = summary(rows)
    L = ["# Danh sách câu cần duyệt", "", "File đọc/lên kế hoạch; quyết định nhập trong UI (`review_testset.py`).", ""]
    for title, items in HUONG_DAN:
        L += [f"## {title}", ""] + [f"- {i}" if not i[0].isdigit() else i for i in items] + [""]
    L += ["## Tổng kết", "", "| buổi | doc_type | expected_behavior | số câu |", "|---|---|---|---|"]
    L += [f"| {b} | {d} | {e} | {n} |" for (b, d, e), n in sorted(s["pivot"].items())]
    L += ["", "| yêu cầu | số câu |", "|---|---|"] + [f"| {KINDS[k]} | {n} |" for k, n in s["kinds"].most_common()] + [""]
    for b in (1, 2, 3):
        sub = [r for r in rows if r["buoi"] == b]
        L += [f"## Buổi {b} ({len(sub)} câu)", "", "| " + " | ".join(COLS[1:]) + " |", "|" + "---|" * (len(COLS) - 1)]
        L += ["| " + " | ".join(esc(r[c]) for c in COLS[1:]) + " |" for r in sub] + [""]
    Path(path).write_text("\n".join(L), encoding="utf-8")


def write_xlsx(rows: list[dict], path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = Workbook()
    ws = wb.active
    ws.title = "Duyệt"
    ws.append(COLS)
    for r in rows:
        ws.append([r[c] for c in COLS])
    widths = {"buoi": 6, "stt": 5, "id": 12, "doc_type": 12, "type": 12, "expected_behavior": 14, "khoa": 6, "cau_hoi": 48, "cau_tra_loi_tham_chieu": 36,
              "ten_van_ban": 34, "phien_ban": 26, "trich_doan_span": 60, "ngu_canh": 70, "khac_that": 9, "doan_khac_nhau": 60, "lexical_overlap": 9, "co": 22, "CAN_KIEM_TRA": 70, "quyet_dinh": 14, "ghi_chu": 28}
    for i, c in enumerate(COLS, 1):
        ws.column_dimensions[get_column_letter(i)].width = widths[c]
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F6FEB")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    col = get_column_letter(COLS.index("quyet_dinh") + 1)
    dv = DataValidation(type="list", formula1='"' + ",".join(DECISIONS) + '"', allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"{col}2:{col}{max(2, len(rows) + 1)}")
    h = wb.create_sheet("Huong_dan")
    h.column_dimensions["A"].width = 120
    for title, items in HUONG_DAN:
        h.append([title])
        h.cell(h.max_row, 1).font = Font(bold=True, size=12)
        for i in items:
            h.append([i])
            h.cell(h.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
        h.append([])
    t = wb.create_sheet("Tong_ket")
    s = summary(rows)
    t.append(["buoi", "doc_type", "expected_behavior", "so_cau"])
    for (b, d, e), n in sorted(s["pivot"].items()):
        t.append([b, d, e, n])
    t.append([])
    t.append(["yeu_cau", "so_cau"])
    for k, n in s["kinds"].most_common():
        t.append([KINDS[k], n])
    for cell in (t[1], t[t.max_row - len(s["kinds"])]):
        for c in cell:
            c.font = Font(bold=True)
    for col_, w in zip("ABCD", (48, 18, 28, 10)):
        t.column_dimensions[col_].width = w
    wb.save(path)


def export(qpath: Path, out_dir: Path, meta: dict | None = None) -> dict:
    meta = meta or G.load_doc_meta()
    rows = build_rows(T.load_questions(qpath), meta)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_xlsx(rows, out_dir / "review_checklist.xlsx")
    write_md(rows, out_dir / "review_checklist.md")
    return {"rows": rows, **summary(rows)}
