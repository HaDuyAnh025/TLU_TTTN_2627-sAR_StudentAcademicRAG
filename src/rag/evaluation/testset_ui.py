"""Giao diện DUYỆT câu hỏi đánh giá retrieval (cùng khuôn table_vlm_review_ui: chỉ thư viện chuẩn, http.server, nghe 127.0.0.1).

  python scripts/review_testset.py --reviewer "Tên bạn"                 # mở http://127.0.0.1:8770
  python scripts/review_testset.py --reviewer "Tên bạn" --shard 2/3     # hàng đợi riêng: người thứ 2 trong 3 người

Đọc/ghi data/eval/questions.jsonl (ghi atomic + .bak có timestamp) và nhật ký data/eval/questions_review_log.jsonl.
Nhiều người: mỗi người một bản sao + một --shard khác nhau; sau đó `python scripts/gen_testset.py --merge <file của từng người>`.
Chế độ "Ngoài phạm vi" có nút chạy thử retrieval (hybrid, c2) - cần Qdrant + khóa OpenAI (embedding câu hỏi); không có thì UI báo lỗi, các chức năng khác vẫn chạy.
UI KHÔNG sửa data/processed/, KHÔNG chạy lại chunking/index.
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata
import webbrowser
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from rag.config import ROOT
from rag.evaluation import testset as T

REJECT_REASONS = {"sai_dap_an": "Đáp án/span sai", "khong_ro": "Câu hỏi mơ hồ/không tự đứng được", "chep_nguyen_van": "Chép nguyên văn tài liệu",
                  "kien_thuc_chung": "Trả lời được bằng kiến thức chung", "trung": "Trùng câu khác", "co_ten_that": "Có tên người thật",
                  "khong_thuc_te": "Sinh viên không hỏi kiểu này", "co_trong_kho": "(Ngoài phạm vi) kho thực sự có câu trả lời", "khac": "Lý do khác"}
TYPES = list(T.TYPES) + ["ngoai_pham_vi"]


def slug(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "").replace("đ", "d").replace("Đ", "D")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-zA-Z0-9]+", "", s).lower() or "nguoi"


ACTION_MAP = {"chấp nhận": "accept", "chap nhan": "accept", "accept": "accept", "sửa": "edit", "sua": "edit", "edit": "edit", "loại": "reject", "loai": "reject",
              "reject": "reject", "không chắc": "unsure", "khong chac": "unsure", "unsure": "unsure"}
ACTION_COLS = ("de_xuat", "de_xuat_cuoi", "de_xuat_chatbot")
BAC_OK = {"dai_hoc", "lien_thong", "vua_lam_vua_hoc", "sau_dai_hoc", "ngan_han"}
WARN_KEYS = ("CHỌN LẠI SPAN", "CHỌN SPAN", "KIỂM SPAN", "THÊM MỐC")
KEEP = {"", "(giữ nguyên)", "giữ nguyên", "-", "none", "nan"}


def read_tables(path: Path, sheet: str | None = None) -> list[tuple[str, list[dict]]]:
    """Đọc .csv (UTF-8, có/không BOM) hoặc .xlsx thành [(tên sheet, list dict theo tiêu đề cột)].
    sheet: None = sheet đầu; "all" = mọi sheet; tên = đúng sheet đó."""
    import csv
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            return [("csv", [{k.strip(): (v or "") for k, v in r.items() if k} for r in csv.DictReader(f)])]
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    if sheet in (None, ""):
        sheets = wb.worksheets[:1]
    elif sheet == "all":
        sheets = wb.worksheets
    else:
        names = [x.strip() for x in sheet.split(",") if x.strip()]   # "A,B,C": đọc theo thứ tự này, sheet sau ghi đè sheet trước
        miss = [n for n in names if n not in wb.sheetnames]
        if miss:
            raise ValueError(f"không có sheet {miss} (có: {wb.sheetnames})")
        sheets = [wb[n] for n in names]
    out = []
    for ws in sheets:
        it = ws.iter_rows(values_only=True)
        head = [str(c).strip() if c is not None else "" for c in next(it)]
        out.append((ws.title, [{h: ("" if c is None else str(c)) for h, c in zip(head, row) if h} for row in it if any(c is not None for c in row)]))
    return out


def read_table(path: Path, sheet: str | None = None) -> list[dict]:
    return [r for _, rows in read_tables(path, sheet) for r in rows]


def parse_suggestion(row: dict, source: str, override: bool = False) -> dict:
    col = next((c for c in ACTION_COLS if (row.get(c) or "").strip()), None)
    act = (row.get(col) or "").strip().lower() if col else ""
    sg = {"source": source, "time": T.now(), "ly_do": (row.get("ly_do") or row.get("ly_do_ghi_de") or row.get("ghi_chu") or "").strip()}
    if (row.get("muc_do_tin_cay") or "").strip():
        sg["tin_cay"] = row["muc_do_tin_cay"].strip()
    if act:
        if act not in ACTION_MAP:
            raise ValueError(f"đề xuất không hợp lệ: '{row.get(col)}'")
        sg["action"] = ACTION_MAP[act]
    else:
        sg["action"] = "edit"          # chỉ có trường *_moi: coi là Sửa
    for k in ("cau_hoi_moi", "dap_an_moi"):
        v = (row.get(k) or "").strip()
        sg[k] = "" if v.lower() in KEEP else v
    eb = (row.get("expected_behavior_moi") or "").strip()
    if eb.lower() in KEEP:
        eb = ""
    if eb and eb not in T.BEHAVIORS:
        raise ValueError(f"expected_behavior_moi không hợp lệ: '{eb}'")
    sg["expected_behavior_moi"] = eb
    kh = (row.get("user_ctx_khoa_moi") or "").strip()
    if kh.lower() in KEEP:
        sg["user_ctx_khoa_moi"] = None
    else:
        try:
            sg["user_ctx_khoa_moi"] = int(float(kh))
        except ValueError:
            raise ValueError(f"user_ctx_khoa_moi không phải số: '{kh}'") from None
    bac = (row.get("user_ctx_bac_moi") or "").strip()
    if bac.lower() in KEEP:
        bac = ""
    if bac and bac not in BAC_OK:
        raise ValueError(f"user_ctx_bac_moi không hợp lệ: '{bac}' (một trong {sorted(BAC_OK)})")
    sg["user_ctx_bac_moi"] = bac
    # từ khóa cảnh báo CHỈ xét trong ly_do của nguồn ghi đè (người duyệt); ghi chú/kết quả của chatbot có thể nói "đã làm xong"
    up = sg["ly_do"].upper() if override else ""
    sg["canh_bao"] = [k for k in WARN_KEYS if k in up]
    sg["bat_chon_span"] = sg["action"] != "reject" and any(k in up for k in ("CHỌN SPAN", "CHỌN LẠI SPAN"))
    if not col and not any(sg[k] for k in ("cau_hoi_moi", "dap_an_moi", "expected_behavior_moi", "user_ctx_bac_moi")) and sg["user_ctx_khoa_moi"] is None:
        raise ValueError("dòng trống: không có đề xuất và không có trường *_moi")
    return sg


class Store:
    def __init__(self, qpath: Path, log_path: Path, ui_dir: Path, docs_dir: Path | None = None, reviewer: str = "", shard: tuple[int, int] = (1, 1),
                 retriever_factory=None, doc_meta: dict | None = None) -> None:
        self.qpath, self.log_path, self.ui_dir, self.docs_dir = Path(qpath), Path(log_path), Path(ui_dir), docs_dir
        self.reviewer, self.shard = reviewer, shard
        self.lock = threading.RLock()
        self._retriever_factory, self._retriever = retriever_factory, None
        self._meta = doc_meta
        self._mtime = None
        self.rows: list[dict] = []
        self.load()
        self.ui_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------- dữ liệu
    def load(self) -> None:
        with self.lock:
            self.rows = T.load_questions(self.qpath)
            self._mtime = self.qpath.stat().st_mtime_ns if self.qpath.exists() else None

    def _fresh(self) -> None:
        cur = self.qpath.stat().st_mtime_ns if self.qpath.exists() else None
        if cur != self._mtime:
            self.load()

    def save(self) -> None:
        T.save_questions(self.rows, self.qpath)
        self._mtime = self.qpath.stat().st_mtime_ns

    def meta(self) -> dict:
        if self._meta is None:
            from rag.evaluation.testset_gen import load_doc_meta
            self._meta = load_doc_meta()
        return self._meta

    def by_id(self, qid: str) -> dict:
        for r in self.rows:
            if r["id"] == qid:
                return r
        raise KeyError(qid)

    def _mine(self, i: int, r: dict) -> bool:
        k, n = self.shard
        return n <= 1 or i % n == k - 1 or r.get("review", {}).get("reviewer") == self.reviewer and r.get("created_by") == "human"

    # ---------------------------------------------------------- hàng đợi
    def queue(self, mode: str = "llm", doc_type: str = "", status: str = "pending", q: str = "") -> list[dict]:
        """mode: llm (câu in_scope do LLM/người viết) | oos (ngoài phạm vi) | all. status: pending|all|sug (có đề xuất chưa áp dụng)|<trạng thái>.
        q: tìm theo id hoặc chữ trong câu hỏi; có q thì bỏ lọc mode và status (tìm trong mọi câu)."""
        with self.lock:
            self._fresh()
            out = []
            ordered = sorted(range(len(self.rows)), key=lambda i: self.rows[i]["id"])
            for pos, i in enumerate(ordered):
                r = self.rows[i]
                if not self._mine(pos, r):
                    continue
                oos = r["expected_behavior"] == "refuse"
                ql = (q or "").strip().lower()
                if ql:
                    if ql not in r["id"].lower() and ql not in r["question"].lower():
                        continue
                    mode_, status_ = "all", "all"
                else:
                    mode_, status_ = mode, status
                if (mode_ == "oos") != oos and mode_ != "all":
                    continue
                if doc_type and r["doc_type"] != doc_type:
                    continue
                st = r["review"]["status"]
                if status_ == "pending" and st not in ("pending", "unsure"):
                    continue
                if status_ == "sug":
                    sg = r.get("suggestion")
                    if not sg or sg.get("applied_by"):
                        continue
                elif status_ not in ("pending", "all") and st != status_:
                    continue
                out.append({"id": r["id"], "question": r["question"][:90], "status": st, "doc_type": r["doc_type"], "type": r["type"],
                            "flags": r.get("flags", []), "created_by": r["created_by"], "de_xuat": bool(r.get("suggestion"))})
            return out

    def progress(self) -> dict:
        with self.lock:
            mine = [r for pos, r in enumerate(sorted(self.rows, key=lambda r: r["id"])) if self._mine(pos, r)]
            c = Counter(r["review"]["status"] for r in mine)
            return {"total": len(mine), "pending": c["pending"], "unsure": c["unsure"], "done": len(mine) - c["pending"] - c["unsure"], "by_status": dict(c),
                    "doc_types": sorted({r["doc_type"] for r in mine})}

    # ---------------------------------------------------------- văn bản
    def doc_info(self, doc_id: str) -> dict:
        m = self.meta().get(doc_id, {})
        return {"doc_id": doc_id, "title": m.get("title") or m.get("doc_heading") or doc_id, "doc_type": m.get("doc_type", ""), "status": m.get("status", ""),
                "khoa": [m.get("khoa_tu"), m.get("khoa_den")], "in_scope": m.get("in_scope")}

    def doc_slice(self, doc_id: str, start: int, end: int, pad: int = 1800, full: bool = False) -> dict:
        t = T.load_doc_text(doc_id, self.docs_dir)
        lo, hi = (0, len(t)) if full else (max(0, start - pad), min(len(t), end + pad))
        return {**self.doc_info(doc_id), "offset": lo, "total": len(t), "text": t[lo:hi], "sha": T.sha256_text(t)[:16]}

    def docs_list(self, doc_type: str = "", q: str = "", limit: int = 60) -> list[dict]:
        ql = q.lower().strip()
        out = []
        for d, m in self.meta().items():
            if not m.get("in_scope") or m.get("trung_voi"):
                continue
            if doc_type and m.get("doc_type") != doc_type:
                continue
            title = (m.get("title") or m.get("doc_heading") or "")
            if ql and ql not in title.lower() and ql not in d.lower():
                continue
            if not (T.DOCS_DIR / f"{d}.txt").exists() and not (self.docs_dir and Path(self.docs_dir, f"{d}.txt").exists()):
                continue
            out.append({"doc_id": d, "title": title[:120], "doc_type": m.get("doc_type"), "khoa": [m.get("khoa_tu"), m.get("khoa_den")]})
            if len(out) >= limit:
                break
        return out

    def detail(self, qid: str) -> dict:
        with self.lock:
            self._fresh()
            r = self.by_id(qid)
            ex = r.get("expected") or []
            doc = None
            if ex:
                s = min(e["char_start"] for e in ex if e["doc_id"] == ex[0]["doc_id"])
                en = max(e["char_end"] for e in ex if e["doc_id"] == ex[0]["doc_id"])
                doc = self.doc_slice(ex[0]["doc_id"], s, en)
            return {"q": r, "doc": doc, "reasons": REJECT_REASONS, "types": TYPES}

    # ---------------------------------------------------------- thao tác duyệt
    def _log(self, rec: dict) -> None:
        T.append_log(self.log_path, {"time": T.now(), **rec})

    def _apply_fields(self, r: dict, p: dict) -> list[str]:
        changed = []
        if "question" in p and p["question"].strip() != r["question"]:
            r["question"] = p["question"].strip()
            changed.append("question")
        if "answer_ref" in p and p["answer_ref"] != r.get("answer_ref"):
            r["answer_ref"] = p["answer_ref"]
            changed.append("answer_ref")
        if p.get("type") and p["type"] != r["type"]:
            if p["type"] not in TYPES:
                raise ValueError(f"type không hợp lệ: {p['type']}")
            r["type"] = p["type"]
            changed.append("type")
        if "khoa" in p:
            k = p["khoa"]
            ctx = dict(r.get("user_ctx") or {})
            if k in (None, "", 0):
                ctx.pop("khoa", None)
            else:
                ctx["khoa"] = int(k)
            if ctx != r.get("user_ctx"):
                r["user_ctx"] = ctx
                changed.append("user_ctx")
        if p.get("bac_dao_tao"):
            if p["bac_dao_tao"] not in BAC_OK:
                raise ValueError("bac_dao_tao không hợp lệ")
            ctx = dict(r.get("user_ctx") or {})
            if ctx.get("bac_dao_tao") != p["bac_dao_tao"]:
                ctx["bac_dao_tao"] = p["bac_dao_tao"]
                r["user_ctx"] = ctx
                if "user_ctx" not in changed:
                    changed.append("user_ctx")
        if "expected" in p:
            new = [T.fix_span(e, self.docs_dir) for e in p["expected"]]
            for e in new:
                if e["char_end"] <= e["char_start"]:
                    raise ValueError("span rỗng")
            old = [(e["doc_id"], e["char_start"], e["char_end"]) for e in (T.fix_span(x, self.docs_dir) for x in r.get("expected") or [])]
            if [(e["doc_id"], e["char_start"], e["char_end"]) for e in new] != old:
                r["expected"] = new
                changed.append("expected")
        if "expected_behavior" in p and p["expected_behavior"] != r["expected_behavior"]:
            if p["expected_behavior"] not in T.BEHAVIORS:
                raise ValueError("expected_behavior không hợp lệ")
            was = r["expected_behavior"]
            r["expected_behavior"] = p["expected_behavior"]
            r["in_scope"] = p["expected_behavior"] != "refuse"
            changed.append("expected_behavior")
            if p["expected_behavior"] == "answer" and was == "ask_clarify_or_multi_version" and len({e["doc_id"] for e in r.get("expected") or []}) > 1:
                r["expected_match"] = "any"   # span của BẤT KỲ phiên bản nào cũng tính là trúng (bộ chấm)
            elif p["expected_behavior"] != "answer":
                r.pop("expected_match", None)
            if p["expected_behavior"] == "refuse" and not r.get("doc_type"):   # câu chưa từng có span: gắn nhãn ngoài phạm vi
                r["doc_type"], r["type"] = "ngoai_pham_vi", "ngoai_pham_vi"
                r.setdefault("oos_kind", "cung_linh_vuc")
        if p.get("expected_match") == "any" and r["expected_behavior"] == "answer" and r.get("expected_match") != "any":
            r["expected_match"] = "any"
            changed.append("expected_match")
        if r.get("expected") and not r.get("doc_type"):
            r["doc_type"] = self.meta().get(r["expected"][0]["doc_id"], {}).get("doc_type") or ""
            changed.append("doc_type")
        if changed and r.get("expected"):
            r["lexical_overlap"] = T.recompute_overlap(r, self.docs_dir)
        return changed

    def review(self, qid: str, action: str, reviewer: str, p: dict | None = None) -> dict:
        """action: accept | edit | reject | unsure."""
        p = p or {}
        if not reviewer:
            raise ValueError("chưa nhập tên người duyệt")
        if action not in ("accept", "edit", "reject", "unsure"):
            raise ValueError("action không hợp lệ")
        with self.lock:
            self._fresh()
            r = self.by_id(qid)
            changed = self._apply_fields(r, p) if action in ("accept", "edit") else []
            if action in ("accept", "edit"):
                if r["expected_behavior"] in ("answer",) and not r.get("expected"):
                    raise ValueError("câu cần trả lời phải có ít nhất 1 span đáp án")
                if r["expected_behavior"].startswith("ask_clarify") and len({e["doc_id"] for e in r.get("expected") or []}) < 2:
                    raise ValueError("ask_clarify cần span ở >= 2 tài liệu (mỗi phiên bản một span); chọn thêm span ở tài liệu khác (ô 'Mở tài liệu khác')")
                if r["type"] == "nhieu_doan" and len(r.get("expected") or []) < 2:
                    raise ValueError("loại nhieu_doan cần >= 2 span")
                if "kien_thuc_chung" in r.get("flags", []) and p.get("xac_nhan_kien_thuc_chung") is None and action == "accept":
                    raise ValueError("LLM đánh dấu 'trả lời được bằng kiến thức chung': tích xác nhận (không phải kiến thức chung) rồi mới chấp nhận, hoặc Loại")
                if "co_the_co_ten_rieng" in r.get("flags", []) and p.get("xac_nhan_ten") is None and action == "accept":
                    raise ValueError("Câu có thể chứa tên riêng: tích xác nhận không có tên người thật")
            status = {"accept": "accepted", "edit": "edited", "reject": "rejected", "unsure": "unsure"}[action]
            if action == "accept" and changed:
                status = "edited"
            note = (p.get("note") or "")
            if action == "reject":
                reason = p.get("reason") or "khac"
                if reason not in REJECT_REASONS:
                    raise ValueError("lý do loại không hợp lệ")
                note = (reason + (": " + note if note else ""))
            r["review"] = {"status": status, "reviewer": reviewer, "time": T.now(), "note": note}
            if status in ("accepted", "edited"):
                r["flags"] = [f for f in r.get("flags", []) if f not in ("kien_thuc_chung", "co_the_co_ten_rieng")] if (p.get("xac_nhan_kien_thuc_chung") or p.get("xac_nhan_ten")) else r.get("flags", [])
            self.save()
            self._log({"reviewer": reviewer, "id": qid, "action": action, "status": status, "changed": changed, "note": note})
            return {"ok": True, "status": status, "changed": changed}

    # ---------------------------------------------------------- đề xuất nhập từ file (chatbot / người duyệt khác)
    def import_suggestions(self, path: Path, source: str, sheet: str | None = None) -> dict:
        """Nhập đề xuất từ .xlsx/.csv vào trường `suggestion` của câu. KHÔNG đổi review.status và KHÔNG đổi nội dung câu:
        chỉ khi người duyệt bấm "Xác nhận đề xuất" trong UI mới áp dụng. Nhập sau ghi đè nhập trước (cùng id), trừ khi đề xuất cũ là
        'ghi đè' (nguồn có "ghi_de" hoặc cột ghi_de có giá trị) và đề xuất mới thì không."""
        tables = read_tables(Path(path), sheet)   # cùng file nhiều sheet: sheet sau ghi đè sheet trước (cùng id)
        rows = [(name, r) for name, rs in tables for r in rs]
        override_src = "ghi_de" in source.lower()
        out = {"file": str(path), "source": source, "rows": len(rows), "sheets": {n: len(rs) for n, rs in tables}, "imported": 0, "replaced": 0,
               "kept_override": 0, "errors": []}
        with self.lock:
            self._fresh()
            for i, (sheet_name, row) in enumerate(rows, 2):
                qid = (row.get("id") or "").strip()
                try:
                    sug = parse_suggestion(row, source, override_src or bool((row.get("ghi_de") or "").strip()))
                    r = self.by_id(qid)
                except KeyError:
                    out["errors"].append({"id": qid, "dong": i, "sheet": sheet_name, "loi": "không có id này trong questions.jsonl"})
                    continue
                except ValueError as e:
                    out["errors"].append({"id": qid, "dong": i, "sheet": sheet_name, "loi": str(e)})
                    continue
                sug["override"] = override_src or bool((row.get("ghi_de") or "").strip())
                sug["span_baseline"] = [[e["doc_id"], e["char_start"], e["char_end"]] for e in r.get("expected") or []]
                old = r.get("suggestion")
                if old and old.get("override") and not sug["override"]:
                    out["kept_override"] += 1
                    continue
                if old:
                    out["replaced"] += 1
                r["suggestion"] = sug
                out["imported"] += 1
            if out["imported"]:
                self.save()
            self._log({"reviewer": self.reviewer, "action": "import_suggestions", "file": Path(path).name, "source": source, "imported": out["imported"],
                       "errors": len(out["errors"])})
        return out

    def clear_suggestions(self, source: str | None = None) -> int:
        """Xóa đề xuất chưa được xác nhận (của một nguồn, hoặc tất cả). Đề xuất đã áp dụng (applied_by) được giữ."""
        n = 0
        with self.lock:
            self._fresh()
            for r in self.rows:
                sg = r.get("suggestion")
                if sg and not sg.get("applied_by") and (source is None or sg.get("source") == source):
                    del r["suggestion"]
                    n += 1
            if n:
                self.save()
                self._log({"reviewer": self.reviewer, "action": "clear_suggestions", "source": source, "n": n})
        return n

    def run_auto_checks(self, acfg: dict) -> dict:
        """Hai kiểm tra tự động, CHỈ báo + ghi `auto_check` vào câu (không đổi nội dung/trạng thái/đề xuất):
        a. span nằm trong BẢNG của thông báo có danh sách sinh viên (dữ liệu cá nhân) => nên Loại;
        b. span thuộc tài liệu sắp thành trung_voi => tìm cùng quote trong bản còn giữ và đề xuất span mới."""
        prefixes = tuple(acfg.get("danh_sach_sv_prefixes") or [])
        dup = {x["bo"]: x["giu"] for x in acfg.get("trung_voi") or []}
        rep = {"danh_sach_sv": [], "chuyen_span": [], "khong_tim_thay": [], "da_la_loai": []}
        with self.lock:
            self._fresh()
            for r in self.rows:
                ac: dict = {}
                spans = r.get("expected") or []
                hit_sv = []
                for e in spans:
                    if e["doc_id"].startswith(prefixes) if prefixes else False:
                        t = T.load_doc_text(e["doc_id"], self.docs_dir)
                        line = t[t.rfind("\n", 0, e["char_start"]) + 1:]
                        if line.lstrip().startswith("|"):
                            hit_sv.append(e["doc_id"])
                if hit_sv:
                    ac["loai_danh_sach_sv"] = {"doc_ids": sorted(set(hit_sv)), "de_xuat": "Loại", "ly_do": "span nằm trong bảng danh sách sinh viên (dữ liệu cá nhân)"}
                    rep["danh_sach_sv"].append(r["id"])
                    if (r.get("suggestion") or {}).get("action") == "reject":
                        rep["da_la_loai"].append(r["id"])
                moves = []
                for e in spans:
                    if e["doc_id"] in dup:
                        keep = dup[e["doc_id"]]
                        loc = T.locate_quote(T.load_doc_text(keep, self.docs_dir), e["quote"], None, 0.9)
                        new = None
                        if loc["method"] != "none":
                            new = T.fix_span({"doc_id": keep, "char_start": loc["char_start"], "char_end": loc["char_end"]}, self.docs_dir)
                            new = {k: new[k] for k in ("doc_id", "char_start", "char_end", "quote")}
                        moves.append({"tu": {k: e[k] for k in ("doc_id", "char_start", "char_end")}, "den": new, "cach_khop": loc["method"], "diem": loc["score"]})
                if moves:
                    ac["chuyen_span"] = moves
                    (rep["chuyen_span"] if all(m["den"] for m in moves) else rep["khong_tim_thay"]).append(r["id"])
                if ac:
                    r["auto_check"] = ac
                else:
                    r.pop("auto_check", None)
            self.save()
        return rep

    def apply_suggestion(self, qid: str, reviewer: str, note: str = "", expected: list | None = None) -> dict:
        """"Xác nhận đề xuất": áp dụng đề xuất của câu (sửa câu hỏi/đáp án/hành vi/khóa, rồi chấp nhận/sửa/loại/không chắc)."""
        with self.lock:
            self._fresh()
            r = self.by_id(qid)
            sg = r.get("suggestion")
            if not sg:
                raise ValueError("câu này không có đề xuất")
            eff = [[e["doc_id"], e["char_start"], e["char_end"]] for e in (expected if expected is not None else r.get("expected") or [])]
            if sg.get("bat_chon_span") and sg["action"] != "reject" and (not eff or eff == sg.get("span_baseline")):
                raise ValueError("Đề xuất này yêu cầu CHỌN/CHỌN LẠI SPAN: " + ("chưa có span nào" if not eff else "span chưa được sửa so với lúc nhập")
                                 + ". Chọn span trên văn bản (kéo chuột) rồi mới xác nhận.")
            p: dict = {"note": note or f"đề xuất {sg['source']}: {sg.get('ly_do', '')}"[:300]}
            if sg.get("cau_hoi_moi"):
                p["question"] = sg["cau_hoi_moi"]
            if sg.get("dap_an_moi"):
                p["answer_ref"] = sg["dap_an_moi"]
            if sg.get("expected_behavior_moi"):
                p["expected_behavior"] = sg["expected_behavior_moi"]
            if sg.get("user_ctx_khoa_moi") is not None:
                p["khoa"] = sg["user_ctx_khoa_moi"]
            if sg.get("user_ctx_bac_moi"):
                p["bac_dao_tao"] = sg["user_ctx_bac_moi"]
            if sg.get("expected_match_moi"):
                p["expected_match"] = sg["expected_match_moi"]
            if expected is not None:
                p["expected"] = [{"doc_id": e["doc_id"], "char_start": e["char_start"], "char_end": e["char_end"]} for e in expected]
            if sg["action"] == "reject":
                p["reason"] = "khac"
                p["note"] = sg.get("ly_do") or p["note"]
            res = self.review(qid, sg["action"], reviewer, p)
            r = self.by_id(qid)
            r["suggestion"] = {**sg, "applied_by": reviewer, "applied_time": T.now()}
            self.save()
            return res

    def import_human(self, path: Path) -> dict:
        """Nhập câu do người viết từ .csv/.xlsx (cột cau_hoi, dap_an, expected_behavior, user_ctx_khoa, ghi_chu).
        source="human", status pending, CHƯA có span (chọn span trong giao diện). Bỏ qua câu trùng chữ với câu đã có."""
        tables = read_tables(Path(path))
        out = {"file": str(path), "rows": 0, "imported": 0, "bo_qua_trung": 0, "ids": [], "errors": []}
        valid = {"answer", "refuse", "ask_clarify_or_multi_version"}
        with self.lock:
            self._fresh()
            have = {re.sub(r"\s+", " ", r["question"]).strip().lower() for r in self.rows}
            n = max([int(m.group(1)) for r in self.rows if (m := re.fullmatch(r"qh_(\d+)", r["id"]))] or [0])
            for i, (_, row) in enumerate(((t, r) for t, rs in tables for r in rs), 2):
                out["rows"] += 1
                cau = (row.get("cau_hoi") or "").strip()
                if len(cau) < 6:
                    out["errors"].append({"dong": i, "loi": "thiếu cau_hoi"})
                    continue
                beh = (row.get("expected_behavior") or "answer").strip() or "answer"
                if beh == "ask_clarify":
                    beh = "ask_clarify_or_multi_version"
                if beh not in valid:
                    out["errors"].append({"dong": i, "loi": f"expected_behavior không hợp lệ: {beh}"})
                    continue
                key = re.sub(r"\s+", " ", cau).lower()
                if key in have:
                    out["bo_qua_trung"] += 1
                    continue
                ctx = {"bac_dao_tao": "dai_hoc"}
                k = (row.get("user_ctx_khoa") or "").strip()
                if k:
                    try:
                        ctx["khoa"] = int(float(k))
                    except ValueError:
                        out["errors"].append({"dong": i, "loi": f"user_ctx_khoa không phải số: {k}"})
                        continue
                n += 1
                q = T.new_question(id=f"qh_{n:03d}", question=cau, user_ctx=ctx, in_scope=beh != "refuse", expected_behavior=beh,
                                   type="khau_ngu", doc_type="ngoai_pham_vi" if beh == "refuse" else "", expected=[],
                                   answer_ref=(row.get("dap_an") or "").strip(), created_by="human", source="human",
                                   gen={"model": "", "prompt_sha256": "", "unit": ""}, flags=["nguoi_viet"],
                                   review={"status": "pending", "reviewer": "", "time": "", "note": (row.get("ghi_chu") or "").strip()})
                if beh == "refuse":
                    q["oos_kind"], q["type"] = "khong_lien_quan", "ngoai_pham_vi"
                self.rows.append(q)
                have.add(key)
                out["imported"] += 1
                out["ids"].append(q["id"])
            if out["imported"]:
                self.save()
                self._log({"reviewer": self.reviewer, "action": "import_human", "file": str(path), "n": out["imported"]})
        return out

    def import_test2(self, path: Path, source: str = "test2", prefix: str = "t2_") -> dict:
        """Nhập một BỘ CÂU RIÊNG (file questions riêng, không trộn dev/test cũ) từ csv: stt, nhom, cau_hoi, cau_hoi_truoc, expected_behavior,
        user_ctx_khoa, dap_an, ghi_chu. id = <prefix><stt 3 chữ số>, split = <source>, status pending, chưa có span. cau_hoi_truoc thành lượt
        trước của cùng hội thoại (trường history). ghi_chu "[Người viết]" -> created_by human, còn lại llm. Bỏ qua id đã có."""
        tables = read_tables(Path(path))
        out = {"file": str(path), "rows": 0, "imported": 0, "bo_qua_da_co": 0, "errors": []}
        with self.lock:
            self._fresh()
            have = {r["id"] for r in self.rows}
            for i, row in enumerate((r for _, rs in tables for r in rs), 2):
                out["rows"] += 1
                get = lambda k: (row.get(k) or "").strip()  # noqa: E731,B023
                cau, beh, note = get("cau_hoi"), get("expected_behavior") or "answer", get("ghi_chu")
                if beh == "ask_clarify":
                    beh = "ask_clarify_or_multi_version"
                try:
                    qid = f"{prefix}{int(float(get('stt'))):03d}"
                    ctx = {"bac_dao_tao": "dai_hoc"}
                    if get("user_ctx_khoa"):
                        ctx["khoa"] = int(float(get("user_ctx_khoa")))
                    if not cau or beh not in T.BEHAVIORS:
                        raise ValueError("thiếu cau_hoi hoặc expected_behavior không hợp lệ")
                except ValueError as e:
                    out["errors"].append({"dong": i, "loi": str(e)})
                    continue
                if qid in have:
                    out["bo_qua_da_co"] += 1
                    continue
                refuse = beh == "refuse"
                prev = get("cau_hoi_truoc")
                q = T.new_question(id=qid, question=cau, user_ctx=ctx, in_scope=not refuse, expected_behavior=beh, type="ngoai_pham_vi" if refuse else "khau_ngu",
                                   doc_type="ngoai_pham_vi" if refuse else "", expected=[], answer_ref=get("dap_an"), split=source,
                                   created_by="human" if note.startswith("[Người viết]") else "llm", source=source, nhom=get("nhom"), cau_hoi_truoc=prev,
                                   history=[{"role": "user", "content": prev}] if prev else [], ghi_chu=note, flags=[])
                if refuse:
                    q["oos_kind"] = "khong_lien_quan"
                self.rows.append(q)
                have.add(qid)
                out["imported"] += 1
            if out["imported"]:
                self.save()
                self._log({"reviewer": self.reviewer, "action": "import_test2", "file": Path(path).name, "n": out["imported"]})
        return out

    def add_human(self, reviewer: str, p: dict) -> dict:
        if not reviewer:
            raise ValueError("chưa nhập tên người duyệt")
        question = (p.get("question") or "").strip()
        if len(question) < 6:
            raise ValueError("chưa nhập câu hỏi")
        beh = p.get("expected_behavior") or "answer"
        spans = [T.fix_span(e, self.docs_dir) for e in p.get("expected") or []]
        if beh == "answer" and not spans:
            raise ValueError("chọn ít nhất 1 span đáp án trên văn bản")
        if beh == "answer" and not (p.get("answer_ref") or "").strip():
            raise ValueError("chưa nhập câu trả lời")
        ctx = {"bac_dao_tao": "dai_hoc"}
        if p.get("khoa") not in (None, "", 0):
            ctx["khoa"] = int(p["khoa"])
        dt = p.get("doc_type") or (self.meta().get(spans[0]["doc_id"], {}).get("doc_type") if spans else "ngoai_pham_vi")
        with self.lock:
            self._fresh()
            prefix = f"qh_{slug(reviewer)}_"
            n = 1 + max([int(m.group(1)) for r in self.rows if (m := re.fullmatch(rf"{re.escape(prefix)}(\d+)", r["id"]))] or [0])
            q = T.new_question(id=f"{prefix}{n:03d}", question=question, user_ctx=ctx, in_scope=beh != "refuse", expected_behavior=beh,
                               type=p.get("type") or "khau_ngu", doc_type=dt, expected=spans if beh != "refuse" else [],
                               answer_ref=p.get("answer_ref", ""), created_by="human", gen={"model": "", "prompt_sha256": "", "unit": ""},
                               review={"status": "accepted", "reviewer": reviewer, "time": T.now(), "note": "câu do người viết"}, flags=["nguoi_viet"])
            if beh == "refuse":
                q["oos_kind"], q["type"], q["doc_type"] = p.get("oos_kind") or "khong_lien_quan", "ngoai_pham_vi", "ngoai_pham_vi"
            if spans:
                q["lexical_overlap"] = T.recompute_overlap(q, self.docs_dir)
            self.rows.append(q)
            self.save()
            self._log({"reviewer": reviewer, "id": q["id"], "action": "add_human", "status": "accepted"})
            return {"ok": True, "id": q["id"], "lexical_overlap": q.get("lexical_overlap")}

    # ---------------------------------------------------------- chạy thử retrieval (ngoài phạm vi)
    def probe(self, question: str, user_ctx: dict | None = None, config: str = "c2") -> dict:
        try:
            if self._retriever is None:
                if self._retriever_factory is not None:
                    self._retriever = self._retriever_factory()
                else:
                    from rag.retrieval.retriever import Retriever
                    self._retriever = Retriever()
            res = self._retriever.retrieve(question, config, "hybrid", user_ctx or {"bac_dao_tao": "dai_hoc"})
        except Exception as e:  # noqa: BLE001 - UI phải sống khi Qdrant/khóa API không có
            return {"ok": False, "loi": f"{type(e).__name__}: {e}"}
        top = []
        for c in res.final:
            pl = c["payload"]
            top.append({"rank": len(top) + 1, "chunk_id": c["chunk_id"], "doc_id": pl["doc_id"], "score": round(float(c.get("final_score", 0)), 4),
                        "breadcrumb": pl["embed_text"][:140], "snippet": (pl.get("content") or "")[:300],
                        "char_start": pl.get("char_start"), "char_end": pl.get("char_end")})
        return {"ok": True, "top": top, "timings": res.timings}

    # ---------------------------------------------------------- tổng kết
    def summary(self) -> dict:
        with self.lock:
            self._fresh()
            rows = self.rows
            st = Counter(r["review"]["status"] for r in rows)
            matrix: dict = {}
            for r in rows:
                matrix.setdefault(r["doc_type"], Counter())[r["review"]["status"]] += 1
            kept = [r for r in rows if r["review"]["status"] in T.SCORED]
            tt: dict = {}
            for r in kept:
                tt.setdefault(r["doc_type"], Counter())[r["type"]] += 1
            hist = Counter()
            for r in rows:
                if r["review"]["status"] != "rejected" and r.get("lexical_overlap") is not None:
                    hist[min(9, int(r["lexical_overlap"] * 10))] += 1
            vals = sorted(r["lexical_overlap"] for r in kept if r.get("lexical_overlap") is not None)
            return {"total": len(rows), "by_status": dict(st), "status_x_doctype": {k: dict(v) for k, v in sorted(matrix.items())},
                    "type_x_doctype_accepted": {k: dict(v) for k, v in sorted(tt.items())},
                    "overlap_hist": [hist.get(i, 0) for i in range(10)],
                    "overlap_mean": round(sum(vals) / len(vals), 3) if vals else None, "overlap_median": vals[len(vals) // 2] if vals else None,
                    "split": dict(Counter(r.get("split") or "-" for r in kept)),
                    "behavior": dict(Counter(r["expected_behavior"] for r in kept)),
                    "created_by": dict(Counter(r["created_by"] for r in kept)),
                    "khoa_phu_thuoc": sum(1 for r in kept if "phu_thuoc_khoa" in r.get("flags", []) and r["expected_behavior"] == "answer"),
                    "human": sum(1 for r in kept if r["created_by"] == "human"),
                    "reviewers": dict(Counter(r["review"]["reviewer"] for r in rows if r["review"]["status"] != "pending"))}

    def summary_md(self) -> str:
        s = self.summary()
        L = [f"# Tổng kết bộ câu hỏi ({T.now()})", "", f"Tổng {s['total']} câu; theo trạng thái: {s['by_status']}", "",
             "## Trạng thái × doc_type", "", "| doc_type | " + " | ".join(T.STATUSES) + " |", "|---|" + "---|" * len(T.STATUSES)]
        for d, c in s["status_x_doctype"].items():
            L.append(f"| {d} | " + " | ".join(str(c.get(x, 0)) for x in T.STATUSES) + " |")
        L += ["", "## Câu đã chấp nhận: type × doc_type", "", "| doc_type | " + " | ".join(TYPES) + " |", "|---|" + "---|" * len(TYPES)]
        for d, c in s["type_x_doctype_accepted"].items():
            L.append(f"| {d} | " + " | ".join(str(c.get(x, 0)) for x in TYPES) + " |")
        L += ["", f"## Độ trùng từ (câu chưa bị loại): trung bình {s['overlap_mean']}, trung vị {s['overlap_median']}", "",
              "| khoảng | số câu |", "|---|---|"] + [f"| {i / 10:.1f}–{(i + 1) / 10:.1f} | {n} |" for i, n in enumerate(s["overlap_hist"])]
        L += ["", f"Split (câu đã chấp nhận): {s['split']}; hành vi: {s['behavior']}; người viết: {s['human']}; phụ thuộc khóa (answer): {s['khoa_phu_thuoc']}",
              "", "Tập test CHỈ chạy cuối để báo cáo; KHÔNG chỉnh tham số trên test."]
        return "\n".join(L)

    def export_summary(self) -> Path:
        p = self.qpath.with_name(f"{self.qpath.stem}_summary.md")   # mỗi bộ câu một file tổng kết
        p.write_text(self.summary_md(), encoding="utf-8")
        return p


# ------------------------------------------------------------------ HTTP
def make_handler(main_store: Store, sets: dict[str, Store] | None = None):
    """sets: các bộ câu duyệt riêng {tên: Store}; giao diện gửi tên bộ ở header X-Set, không có/không khớp thì dùng bộ chính."""
    sets = sets or {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _store(self) -> Store:
            return sets.get(self.headers.get("X-Set") or "", main_store)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            u = urlparse(self.path)
            path, q = unquote(u.path), parse_qs(u.query)
            g = lambda k, d="": q.get(k, [d])[0]  # noqa: E731
            store = self._store()
            try:
                if path in ("/", "/index.html"):
                    return self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/state":
                    return self._json(200, {"reviewer": store.reviewer, "progress": store.progress(), "types": TYPES, "reasons": REJECT_REASONS, "sets": list(sets),
                                            "doc_types": sorted({m.get("doc_type") for m in store.meta().values() if m.get("in_scope")})})
                if path == "/api/queue":
                    return self._json(200, {"items": store.queue(g("mode", "llm"), g("doc_type"), g("status", "pending"), g("q")), "progress": store.progress()})
                if path == "/api/q":
                    return self._json(200, store.detail(g("id")))
                if path == "/api/doc":
                    return self._json(200, store.doc_slice(g("doc_id"), int(g("start", "0")), int(g("end", "0")), int(g("pad", "1800")), g("full") == "1"))
                if path == "/api/docs":
                    return self._json(200, store.docs_list(g("doc_type"), g("q")))
                if path == "/api/summary":
                    return self._json(200, store.summary())
            except (KeyError, FileNotFoundError, ValueError) as e:
                return self._json(404, {"ok": False, "loi": f"{type(e).__name__}: {e}"})
            self._json(404, {"ok": False})

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
            try:
                p = json.loads(body.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return self._json(400, {"ok": False, "loi": "JSON không hợp lệ"})
            store = self._store()
            who = (p.get("reviewer") or store.reviewer or "").strip()
            try:
                if self.path == "/api/user":
                    store.reviewer = who
                    return self._json(200, {"ok": True})
                if self.path == "/api/review":
                    return self._json(200, store.review(p["id"], p["action"], who, p))
                if self.path == "/api/suggestion/apply":
                    return self._json(200, store.apply_suggestion(p["id"], who, p.get("note", ""), p.get("expected")))
                if self.path == "/api/add":
                    return self._json(200, store.add_human(who, p))
                if self.path == "/api/probe":
                    return self._json(200, store.probe(p["question"], p.get("user_ctx")))
                if self.path == "/api/summary/export":
                    return self._json(200, {"ok": True, "file": str(store.export_summary())})
            except (KeyError, ValueError, FileNotFoundError) as e:
                return self._json(400, {"ok": False, "loi": f"{type(e).__name__}: {e}"})
            self._json(404, {"ok": False})

    return H


def serve(store: Store, port: int = 8770, open_browser: bool = True, sets: dict[str, Store] | None = None) -> None:
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), make_handler(store, sets))
            break
        except OSError:
            continue
    else:
        raise SystemExit(f"Không mở được cổng nào từ {port}")
    url = f"http://127.0.0.1:{p}/"
    pr = store.progress()
    print(f"{pr['total']} câu trong hàng đợi của bạn ({pr['pending']} chưa duyệt). Mở: {url}   (Ctrl+C để dừng)")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Đã dừng.")


def default_store(reviewer: str = "", shard: tuple[int, int] = (1, 1), qpath: Path | None = None) -> Store:
    cfg = T.testset_config()
    return Store(qpath or cfg["paths"]["questions"], cfg["paths"]["review_log"], ROOT / "data" / "eval" / "testset_ui", reviewer=reviewer, shard=shard)


def extra_sets(reviewer: str = "") -> dict[str, Store]:
    """Các bộ câu riêng đã có file (hiện: test2), mỗi bộ một file câu hỏi và một nhật ký duyệt."""
    paths = T.testset_config()["paths"]
    if not paths.get("test2") or not paths["test2"].exists():
        return {}
    return {"test2": Store(paths["test2"], paths["test2_log"], ROOT / "data" / "eval" / "testset_ui", reviewer=reviewer)}


HTML = r"""<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Duyệt câu hỏi đánh giá</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--bd:#d9dde3;--tx:#1d2330;--mut:#667085;--pri:#1f6feb;--ok:#1a7f37;--bad:#cf222e;--warn:#9a6700}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,Segoe UI,Arial;background:var(--bg);color:var(--tx)}
header{display:flex;gap:12px;align-items:center;padding:8px 14px;background:#fff;border-bottom:1px solid var(--bd);position:sticky;top:0;z-index:5;flex-wrap:wrap}
header h1{font-size:15px;margin:0}nav button{border:1px solid var(--bd);background:#fff;padding:5px 10px;border-radius:6px;cursor:pointer}nav button.on{background:var(--pri);color:#fff;border-color:var(--pri)}
input,select,textarea{font:inherit;border:1px solid var(--bd);border-radius:6px;padding:5px 7px;background:#fff}textarea{width:100%;resize:vertical}
button.b{border:1px solid var(--bd);background:#fff;padding:6px 12px;border-radius:6px;cursor:pointer}button.b:hover{background:#eef2f7}
button.ok{background:var(--ok);color:#fff;border-color:var(--ok)}button.bad{background:var(--bad);color:#fff;border-color:var(--bad)}button.pri{background:var(--pri);color:#fff;border-color:var(--pri)}
main{display:grid;grid-template-columns:330px 1fr;gap:12px;padding:12px}#side{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:8px;max-height:calc(100vh - 90px);overflow:auto}
#list .it{padding:6px;border-bottom:1px solid #eef0f3;cursor:pointer;font-size:13px}#list .it.on{background:#e8f0fe}#list .it small{color:var(--mut)}
.badge{display:inline-block;border-radius:10px;padding:0 7px;font-size:11px;margin-right:4px;background:#eef0f3}.badge.accepted,.badge.edited{background:#dafbe1;color:var(--ok)}.badge.rejected{background:#ffebe9;color:var(--bad)}.badge.unsure{background:#fff8c5;color:var(--warn)}
.card{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:12px;margin-bottom:10px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:6px 0}
.chip{background:#eef0f3;border-radius:5px;padding:1px 7px;font-size:12px}.chip.w{background:#fff8c5;color:var(--warn)}.chip.r{background:#ffebe9;color:var(--bad)}
#doc{white-space:pre-wrap;font:13px/1.55 Consolas,Menlo,monospace;max-height:56vh;overflow:auto;border:1px solid var(--bd);border-radius:6px;padding:8px;background:#fcfcfd;user-select:text}
mark.sp{background:#ffe08a}mark.sel{background:#9fd3ff}mark.cur{background:#ffd166;outline:2px solid #e0a800}.spanrow{border:1px solid var(--bd);border-radius:6px;padding:4px 8px;margin:4px 0;font-size:12px;display:flex;gap:6px;align-items:flex-start}
.spanrow q{flex:1;color:#333}.hint{color:var(--mut);font-size:12px}.err{color:var(--bad)}.okmsg{color:var(--ok)}
table{border-collapse:collapse}td,th{border:1px solid var(--bd);padding:3px 8px;text-align:right}th:first-child,td:first-child{text-align:left}
.probe{border-left:3px solid var(--pri);padding-left:8px;margin:4px 0;font-size:12px}kbd{background:#eee;border:1px solid #ccc;border-radius:3px;padding:0 4px;font-size:11px}
</style></head><body>
<header><h1>Duyệt câu hỏi đánh giá</h1>
<nav><button id="t_llm" class="on">Duyệt câu</button><button id="t_oos">Ngoài phạm vi</button><button id="t_add">Thêm câu người viết</button><button id="t_sum">Tổng kết</button></nav>
<span>Bộ câu: <select id="f_set"><option value="">chính (dev/test)</option></select></span>
<span>Người duyệt: <input id="who" size="16" placeholder="tên của bạn"></span><span id="prog" class="hint"></span><span class="hint">Phím: <kbd>A</kbd> chấp nhận <kbd>E</kbd> lưu sửa <kbd>R</kbd> loại <kbd>U</kbd> không chắc <kbd>J</kbd>/<kbd>K</kbd> sau/trước</span>
<span id="msg"></span></header>
<main id="m">
<aside id="side"><div class="row"><select id="f_dt"><option value="">mọi doc_type</option></select><select id="f_st"><option value="pending">chưa duyệt</option><option value="all">tất cả</option><option value="sug">có đề xuất chưa áp dụng</option><option value="accepted">accepted</option><option value="edited">edited</option><option value="rejected">rejected</option><option value="unsure">unsure</option></select></div><div class="row"><input id="f_q" size="26" placeholder="tìm theo id hoặc chữ trong câu (vd q0089)"></div><div id="list"></div></aside>
<section id="main"></section></main>
<script>
const $=id=>document.getElementById(id);let mode='llm',items=[],idx=-1,cur=null,docv=null,sel=null,repl=-1,state={};
async function api(p,b){const h={'X-Set':$('f_set').value};const r=await fetch(p,b?{method:'POST',headers:{...h,'Content-Type':'application/json'},body:JSON.stringify(b)}:{headers:h});let j;try{j=await r.json()}catch(e){j={ok:false,loi:'lỗi máy chủ'}}return j}
function flash(t,bad){const m=$('msg');m.textContent=t;m.className=bad?'err':'okmsg';setTimeout(()=>{if(m.textContent===t)m.textContent=''},6000)}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
async function init(){state=await api('/api/state');$('who').value=localStorage.getItem('who')||state.reviewer||'';if($('who').value)api('/api/user',{reviewer:$('who').value});
 for(const d of state.doc_types)$('f_dt').insertAdjacentHTML('beforeend',`<option>${esc(d)}</option>`);
 for(const s of state.sets||[])$('f_set').insertAdjacentHTML('beforeend',`<option>${esc(s)}</option>`);$('f_set').value=localStorage.getItem('set')||'';if($('f_set').selectedIndex<0)$('f_set').value='';
 $('f_set').onchange=()=>{localStorage.setItem('set',$('f_set').value);if($('who').value)api('/api/user',{reviewer:$('who').value});$('f_q').value='';$('f_dt').value='';setMode(mode)};setMode('llm')}
$('who').onchange=()=>{localStorage.setItem('who',$('who').value);api('/api/user',{reviewer:$('who').value})};
for(const m of ['llm','oos','add','sum'])$('t_'+m).onclick=()=>setMode(m);$('f_dt').onchange=$('f_st').onchange=()=>loadQueue();$('f_q').oninput=()=>{clearTimeout(window._qt);window._qt=setTimeout(()=>loadQueue(),250)};
async function setMode(m){mode=m;for(const x of ['llm','oos','add','sum'])$('t_'+x).classList.toggle('on',x===m);
 $('side').style.display=(m==='llm'||m==='oos')?'':'none';$('m').style.gridTemplateColumns=(m==='llm'||m==='oos')?'330px 1fr':'1fr';
 if(m==='llm'||m==='oos')await loadQueue();else if(m==='add')viewAdd();else viewSum()}
async function loadQueue(keep){const r=await api(`/api/queue?mode=${mode}&doc_type=${encodeURIComponent($('f_dt').value)}&status=${$('f_st').value}&q=${encodeURIComponent($('f_q').value)}`);items=r.items;const p=r.progress;
 $('prog').textContent=`Của bạn: ${p.done}/${p.total} đã duyệt, ${p.pending} chưa, ${p.unsure} không chắc`;
 $('list').innerHTML=items.map((it,i)=>`<div class="it" data-i="${i}"><span class="badge ${it.status}">${it.status}</span><span class="badge">${esc(it.doc_type)}/${esc(it.type)}</span>${it.flags.length?'<span class="chip w">!</span>':''}${it.de_xuat?'<span class="chip">đề xuất</span>':''}<br>${esc(it.question)}</div>`).join('')||'<p class="hint">Hàng đợi trống.</p>';
 for(const e of $('list').querySelectorAll('.it'))e.onclick=()=>openIdx(+e.dataset.i);
 if(items.length)openIdx(keep!=null?Math.min(keep,items.length-1):0);else{cur=null;$('main').innerHTML='<div class="card">Không còn câu nào trong bộ lọc này.</div>'}}
async function openIdx(i){idx=i;for(const e of $('list').querySelectorAll('.it'))e.classList.toggle('on',+e.dataset.i===i);const e=$('list').querySelector(`.it[data-i="${i}"]`);if(e)e.scrollIntoView({block:'nearest'});
 const d=await api('/api/q?id='+items[i].id);cur=d.q;docv=d.doc;sel=null;repl=-1;viewQ(d)}
function overlapChip(v){if(v==null)return'';const c=v>0.7?'r':v>0.5?'w':'';return `<span class="chip ${c}" title="tỉ lệ token câu hỏi có trong span">trùng từ ${v}</span>`}
function viewQ(d){const q=cur;const oos=q.expected_behavior==='refuse';
 $('main').innerHTML=`<div class="card"><div class="row"><b>${esc(q.id)}</b><span class="badge ${q.review.status}">${q.review.status}</span><span class="chip">${esc(q.doc_type)}</span><span class="chip">${esc(q.expected_behavior)}</span>${q.expected_match?`<span class="chip w">expected_match ${esc(q.expected_match)}</span>`:''}
 ${q.split?`<span class="chip">${q.split}</span>`:''}${overlapChip(q.lexical_overlap)}${q.version_note?`<span class="chip w">${esc(q.version_note)}</span>`:''}${(q.flags||[]).map(f=>`<span class="chip w">${esc(f)}</span>`).join('')}<span class="hint">${esc(q.created_by)} · ${esc((q.gen||{}).model||'')}</span></div>
 ${q.nhom?`<div class="row"><span class="chip">nhóm ${esc(q.nhom)}</span><span class="hint">${esc(q.ghi_chu||'')}</span></div>`:''}${q.cau_hoi_truoc?`<div class="card" style="background:#eef2f7">Lượt trước của hội thoại: <b>${esc(q.cau_hoi_truoc)}</b></div>`:''}
 <div class="hint">Câu hỏi</div><textarea id="q_q" rows="2">${esc(q.question)}</textarea>
 ${oos?'':`<div class="hint">Câu trả lời tham chiếu</div><textarea id="q_a" rows="2">${esc(q.answer_ref)}</textarea>`}
 <div class="row">Loại <select id="q_t">${d.types.map(t=>`<option ${t===q.type?'selected':''}>${t}</option>`).join('')}</select> Khóa (user_ctx) <input id="q_k" size="3" value="${q.user_ctx&&q.user_ctx.khoa||''}">
 Hành vi <select id="q_b">${['answer','refuse','ask_clarify_or_multi_version'].map(t=>`<option ${t===q.expected_behavior?'selected':''}>${t}</option>`).join('')}</select>${q.oos_kind?`<span class="chip">${esc(q.oos_kind)}</span>`:''}</div>
 ${sugUI(q)}${autoUI(q)}${oos?probeUI():spansUI()}
 <div class="row">${(q.flags||[]).includes('kien_thuc_chung')?'<label><input type="checkbox" id="x_kt"> xác nhận KHÔNG phải kiến thức chung</label>':''}${(q.flags||[]).includes('co_the_co_ten_rieng')?'<label><input type="checkbox" id="x_ten"> xác nhận không có tên người thật</label>':''}</div>
 <div class="row"><button class="b ok" id="a_ok">Chấp nhận (A)</button><button class="b pri" id="a_ed">Lưu bản sửa (E)</button><select id="rs">${Object.entries(d.reasons).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('')}</select><button class="b bad" id="a_rj">Loại (R)</button><button class="b" id="a_un">Không chắc (U)</button>
 <input id="note" size="30" placeholder="ghi chú" value="${esc(q.review.note||'')}"><button class="b" id="a_pv">◀ K</button><button class="b" id="a_nx">J ▶</button></div></div>
 ${oos?'':`<div class="card"><div class="row"><b id="dtitle"></b><span class="hint" id="dinfo"></span><button class="b" id="d_more">Mở rộng ±</button><button class="b" id="d_full">Toàn văn</button></div>
 <div class="row">Mở tài liệu khác: <select id="p_dt"><option value="">mọi loại</option>${state.doc_types.map(x=>`<option>${x}</option>`).join('')}</select><input id="p_s" size="26" placeholder="tìm theo tiêu đề / mã"><button class="b" id="p_go">Tìm</button><span class="hint">span của cùng một câu có thể nằm ở nhiều tài liệu (ask_clarify)</span></div><div id="p_list" style="max-height:140px;overflow:auto"></div>
 <div class="hint">Kéo chuột chọn đoạn trên văn bản, rồi bấm nút bên dưới.</div><div id="doc"></div></div>`}`;
 $('a_ok').onclick=()=>act('accept');$('a_ed').onclick=()=>act('edit');$('a_rj').onclick=()=>act('reject');$('a_un').onclick=()=>act('unsure');$('a_nx').onclick=()=>go(1);$('a_pv').onclick=()=>go(-1);
 if(oos){$('pr').onclick=probe}else{drawDoc();bindSel();bindPick(!docv)}}
function bindPick(first){$('p_go').onclick=findDocs2;$('p_s').onkeydown=e=>{if(e.key==='Enter')findDocs2()};$('p_s').onkeyup=e=>e.stopPropagation();if(first)findDocs2()}
async function findDocs2(){const l=await api(`/api/docs?doc_type=${encodeURIComponent($('p_dt').value)}&q=${encodeURIComponent($('p_s').value)}`);$('p_list').innerHTML=l.map(d=>`<div class="it" style="cursor:pointer;padding:3px" data-d="${esc(d.doc_id)}"><span class="chip">${esc(d.doc_type)}</span> ${esc(d.title)}</div>`).join('')||'<span class="hint">không có tài liệu khớp</span>';
 for(const e of $('p_list').querySelectorAll('.it'))e.onclick=async()=>{docv=await api(`/api/doc?doc_id=${encodeURIComponent(e.dataset.d)}&full=1`);sel=null;repl=-1;window._scrolled=1;$('selinfo').textContent='chưa chọn vùng';drawDoc()}}
function autoUI(q){const a=q.auto_check;if(!a)return'';let h='';
 if(a.loai_danh_sach_sv)h+=`<div><b style="color:#cf222e">Tự động: nên LOẠI</b> — ${esc(a.loai_danh_sach_sv.ly_do)}</div>`;
 if(a.chuyen_span){const ok=a.chuyen_span.every(m=>m.den);h+=`<div><b style="color:#9a6700">Tự động: span thuộc tài liệu sắp bị loại (trùng)</b> — ${ok?'đã tìm thấy cùng đoạn ở bản còn giữ':'<span class="err">không tìm thấy cùng đoạn ở bản còn giữ</span>'}`+
  a.chuyen_span.map(m=>m.den?`<div class="spanrow"><span>${esc(m.den.doc_id.slice(0,14))} [${m.den.char_start}-${m.den.char_end}] (${esc(m.cach_khop)})</span><q>${esc(m.den.quote.slice(0,200))}</q></div>`:'').join('')+(ok?`<button class="b" onclick="useAutoSpan()">Dùng span đề xuất (chưa lưu)</button>`:'')+'</div>'}
 return `<div class="card" style="background:#ffebe9">${h}<div class="hint">Chỉ báo, không tự sửa.</div></div>`}
window.useAutoSpan=()=>{const a=cur.auto_check.chuyen_span;const olds=a.map(m=>m.tu.doc_id+':'+m.tu.char_start);cur.expected=cur.expected.filter(e=>!olds.includes(e.doc_id+':'+e.char_start)).concat(a.map(m=>m.den));
 flash('Đã đặt span mới vào danh sách (chưa lưu): bấm Lưu bản sửa (E) hoặc Xác nhận đề xuất');if($('spans'))refreshSpans()};
function sugUI(q){const g=q.suggestion;if(!g)return'';const n={accept:'Chấp nhận',edit:'Sửa',reject:'Loại',unsure:'Không chắc'};
 const f=[g.cau_hoi_moi&&`câu hỏi → ${esc(g.cau_hoi_moi)}`,g.dap_an_moi&&`đáp án → ${esc(g.dap_an_moi)}`,g.expected_behavior_moi&&`hành vi → <b>${esc(g.expected_behavior_moi)}</b>`,g.user_ctx_khoa_moi!=null&&`khóa → <b>${g.user_ctx_khoa_moi}</b>`,g.expected_match_moi&&`expected_match → <b>${esc(g.expected_match_moi)}</b> (chỉ được ghi khi bấm "Xác nhận đề xuất")`].filter(Boolean);
 return `<div class="card" style="background:#fff8e1"><b>Đề xuất từ ${esc(g.source)}${g.override?' (ghi đè)':''}: ${n[g.action]}</b>${g.applied_by?` <span class="chip">đã xác nhận bởi ${esc(g.applied_by)}</span>`:''}<br>${f.join('<br>')}${(g.canh_bao||[]).length?`<div style="color:#cf222e;font-weight:700;font-size:15px">⚠ ${g.canh_bao.map(esc).join(' · ')}${g.bat_chon_span?' — phải chọn/sửa span trước khi Xác nhận':''}</div>`:''}<div class="${(g.canh_bao||[]).length?'':'hint'}">${esc(g.ly_do||'')}</div>${g.user_ctx_bac_moi?`<br>bậc → <b>${esc(g.user_ctx_bac_moi)}</b>`:''}
 ${(g.spans_de_xuat||[]).length?`<button class="b pri" onclick="useSugSpans()">Dùng span đề xuất (${g.spans_de_xuat.length} span, ${new Set(g.spans_de_xuat.map(e=>e.doc_id)).size} tài liệu)</button> `:''}<button class="b ok" onclick="applySug()">Xác nhận đề xuất</button> <span class="hint">(áp dụng đề xuất; hoặc tự quyết bằng các nút bên dưới)</span></div>`}
window.useSugSpans=async()=>{const g=cur.suggestion;if(!g||!(g.spans_de_xuat||[]).length||!$('spans'))return;
 if((cur.expected||[]).length&&!confirm('Thay các span hiện có bằng span đề xuất? (chưa lưu, bấm Lưu bản sửa / Chấp nhận để lưu)'))return;
 cur.expected=g.spans_de_xuat.map(e=>({doc_id:e.doc_id,char_start:e.char_start,char_end:e.char_end,quote:e.quote}));sel=null;repl=-1;
 const f=cur.expected[0];docv=await api(`/api/doc?doc_id=${encodeURIComponent(f.doc_id)}&start=${f.char_start}&end=${f.char_end}`);window._scrolled=0;refreshSpans();
 flash(`Đã đặt ${cur.expected.length} span đề xuất (chưa lưu). Kiểm tra rồi bấm Chấp nhận / Lưu bản sửa.`)};
window.applySug=async()=>{const r=await api('/api/suggestion/apply',{id:cur.id,reviewer:$('who').value,note:$('note').value,expected:(cur.expected||[]).map(e=>({doc_id:e.doc_id,char_start:e.char_start,char_end:e.char_end}))});if(!r.ok)return flash(r.loi,1);flash('Đã xác nhận đề xuất: '+r.status);window._scrolled=0;await loadQueue(idx)};
function spansUI(){const ex=cur.expected||[];return `<div class="hint">Span đáp án (${ex.length})</div><div id="spans">${ex.map((e,i)=>spanRow(e,i)).join('')||'<span class="err">chưa có span</span>'}</div>
 <div class="row"><button class="b" id="s_add">+ Thêm vùng chọn làm span mới</button><button class="b" id="s_rep" disabled>Thay span đang chọn bằng vùng chọn</button><span id="selinfo" class="hint">chưa chọn vùng</span></div>`}
function spanRow(e,i){return `<div class="spanrow" data-i="${i}"><b>#${i+1}</b><span>${esc(e.doc_id.slice(0,14))} [${e.char_start}-${e.char_end}]</span><q>${esc((e.quote||'').slice(0,220))}</q><button class="b" onclick="pickSpan(${i})">chọn</button><button class="b" onclick="delSpan(${i})">xóa</button></div>`}
window.pickSpan=async i=>{const sp=cur.expected[i];if(sp&&(!docv||docv.doc_id!==sp.doc_id)){docv=await api(`/api/doc?doc_id=${encodeURIComponent(sp.doc_id)}&start=${sp.char_start}&end=${sp.char_end}`);sel=null;window._scrolled=0}repl=i;$('s_rep').disabled=!sel;$('selinfo').textContent=`đang chọn span #${i+1}`+(sel?`; vùng chọn [${sel.s}-${sel.e}]`:'');drawDoc();const m=document.querySelector('mark.cur');if(m)m.scrollIntoView({block:'center'})};
window.delSpan=i=>{cur.expected.splice(i,1);repl=-1;refreshSpans()};
function refreshSpans(){$('spans').innerHTML=cur.expected.map((e,i)=>spanRow(e,i)).join('')||'<span class="err">chưa có span</span>';drawDoc();bindSpanBtns()}
function bindSpanBtns(){if($('s_add'))$('s_add').onclick=()=>{if(!sel)return flash('Chưa chọn vùng trên văn bản',1);cur.expected.push({doc_id:docv.doc_id,char_start:sel.s,char_end:sel.e,quote:docv_text(sel.s,sel.e)});sel=null;refreshSpans()};
 if($('s_rep'))$('s_rep').onclick=()=>{if(!sel||repl<0)return flash('Chọn một span và một vùng',1);cur.expected[repl]={doc_id:docv.doc_id,char_start:sel.s,char_end:sel.e,quote:docv_text(sel.s,sel.e)};sel=null;repl=-1;refreshSpans()}}
function docv_text(s,e){return docv.text.slice(s-docv.offset,e-docv.offset)}
function drawDoc(){if($('doc')&&!docv){$('dtitle').textContent='';$('dinfo').textContent='';$('doc').innerHTML='<span class="hint">Chưa mở tài liệu: tìm và bấm chọn một tài liệu ở trên để chọn span.</span>';return}if(!docv||!$('doc'))return;$('dtitle').textContent=docv.title.slice(0,100);$('dinfo').textContent=`${docv.doc_type} · ${docv.status} · khóa ${docv.khoa.map(x=>x??'∞').join('–')} · ${docv.total} ký tự`;
 const hl=[];(cur.expected||[]).forEach((e,i)=>{if(e.doc_id===docv.doc_id)hl.push({s:e.char_start,e:e.char_end,c:i===repl?'cur':'sp'})});if(sel)hl.push({s:sel.s,e:sel.e,c:'sel'});renderDoc($('doc'),docv.text,docv.offset,hl);
 const m=$('doc').querySelector('mark.sp,mark.cur');if(m&&!window._scrolled){m.scrollIntoView({block:'center'});window._scrolled=1}}
function renderDoc(el,text,base,hl){const pts=new Set([0,text.length]);for(const h of hl){pts.add(Math.max(0,Math.min(text.length,h.s-base)));pts.add(Math.max(0,Math.min(text.length,h.e-base)))}
 const P=[...pts].sort((a,b)=>a-b);let h='';for(let i=0;i<P.length-1;i++){const a=P[i],b=P[i+1];if(a===b)continue;const g=base+a;const cov=hl.filter(x=>x.s<=g&&x.e>=base+b);const c=cov.find(x=>x.c==='sel')||cov.find(x=>x.c==='cur')||cov[0];
  h+=c?`<mark class="${c.c}" data-o="${g}">${esc(text.slice(a,b))}</mark>`:`<span data-o="${g}">${esc(text.slice(a,b))}</span>`}el.innerHTML=h}
function go0(n){const o=n.nodeType===3?n.parentElement:n;const p=o.closest('[data-o]');return p}
function selOff(root){const s=getSelection();if(!s.rangeCount||s.isCollapsed)return null;const r=s.getRangeAt(0);if(!root.contains(r.commonAncestorContainer))return null;
 const f=(n,o,end)=>{if(n.nodeType===3){const p=go0(n);return p?+p.dataset.o+o:null}const ch=n.childNodes[o];if(ch){const p=ch.nodeType===1&&ch.dataset&&ch.dataset.o!=null?ch:go0(ch);return p?+p.dataset.o:null}const l=n.lastChild;return l&&l.dataset?+l.dataset.o+l.textContent.length:null};
 const a=f(r.startContainer,r.startOffset),b=f(r.endContainer,r.endOffset);if(a==null||b==null||b<=a)return null;return{s:a,e:b}}
function bindSel(){bindSpanBtns();const d=$('doc');if(!d)return;d.onmouseup=()=>{const o=selOff(d);if(!o)return;sel=o;getSelection().removeAllRanges();$('selinfo').textContent=`vùng chọn [${o.s}-${o.e}] (${o.e-o.s} ký tự)`+(repl>=0?`; thay span #${repl+1}`:'');if($('s_rep'))$('s_rep').disabled=repl<0;drawDoc()};
 $('d_more').onclick=async()=>{if(!docv)return flash('Chưa mở tài liệu',1);docv=await api(`/api/doc?doc_id=${docv.doc_id}&start=${docv.offset}&end=${docv.offset+docv.text.length}&pad=3000`);drawDoc()};
 $('d_full').onclick=async()=>{if(!docv)return flash('Chưa mở tài liệu',1);docv=await api(`/api/doc?doc_id=${docv.doc_id}&full=1`);drawDoc()}}
function collect(){const q={id:cur.id,question:$('q_q').value,type:$('q_t').value,khoa:$('q_k').value.trim()===''?null:$('q_k').value.trim(),expected_behavior:$('q_b').value,note:$('note').value,reason:$('rs').value,reviewer:$('who').value};
 if($('q_a'))q.answer_ref=$('q_a').value;if(cur.expected_behavior!=='refuse'&&$('q_b').value==='refuse')q.expected=[];else if($('spans'))q.expected=cur.expected.map(e=>({doc_id:e.doc_id,char_start:e.char_start,char_end:e.char_end}));
 if($('x_kt'))q.xac_nhan_kien_thuc_chung=$('x_kt').checked||null;if($('x_ten'))q.xac_nhan_ten=$('x_ten').checked||null;return q}
async function act(a,byKey){if(!cur)return;
 if((a==='accept'||a==='edit')&&cur.suggestion&&!cur.suggestion.applied_by){   // lưu tay sẽ bỏ mất expected_match / đổi hành vi của đề xuất
  if(byKey)return flash('Câu này có đề xuất chưa áp dụng: phím A/E bị chặn. Bấm nút "Xác nhận đề xuất".',1);
  if(!confirm('Câu này có đề xuất chưa áp dụng. Lưu theo nội dung đang hiển thị và BỎ QUA đề xuất (không ghi expected_match, không đổi hành vi theo đề xuất)?'))return}
 const q=collect();if(!q.reviewer)return flash('Nhập tên người duyệt trước',1);q.action=a;const r=await api('/api/review',q);if(!r.ok)return flash(r.loi,1);flash(`${a}: ${r.status}`+(r.changed&&r.changed.length?` (đã sửa: ${r.changed.join(', ')})`:''));window._scrolled=0;await loadQueue(idx)}
function go(d){if(!items.length)return;const i=Math.max(0,Math.min(items.length-1,idx+d));window._scrolled=0;openIdx(i)}
function probeUI(){return `<div class="row"><button class="b pri" id="pr">Chạy thử retrieval (hybrid, c2)</button><span class="hint">Xem kho có THẬT SỰ không chứa câu trả lời. Nếu có: Loại với lý do "kho có câu trả lời".</span></div><div id="pres"></div>`}
async function probe(){$('pres').innerHTML='<span class="hint">đang chạy...</span>';const r=await api('/api/probe',{question:$('q_q').value,user_ctx:cur.user_ctx});
 if(!r.ok){$('pres').innerHTML=`<span class="err">${esc(r.loi)}</span>`;return}$('pres').innerHTML=r.top.map(t=>`<div class="probe"><b>#${t.rank}</b> điểm ${t.score} · ${esc(t.doc_id.slice(0,16))}<br>${esc(t.breadcrumb)}<br><span class="hint">${esc(t.snippet)}</span></div>`).join('')}
document.addEventListener('keydown',e=>{if(e.target.matches('input,textarea,select')||e.ctrlKey||e.metaKey||e.altKey||(mode!=='llm'&&mode!=='oos'))return;const k=e.key.toLowerCase();
 if(k==='a')act('accept',true);else if(k==='e')act('edit',true);else if(k==='r')act('reject');else if(k==='u')act('unsure');else if(k==='j'||k==='arrowright')go(1);else if(k==='k'||k==='arrowleft')go(-1)});
// ---- thêm câu người viết
let addSpans=[],addDoc=null;
function viewAdd(){addSpans=[];addDoc=null;sel=null;$('main').innerHTML=`<div class="card"><b>Thêm câu do người viết</b> <span class="hint">viết như sinh viên thật hỏi, rồi chọn span đáp án trên văn bản</span>
 <div class="hint">Câu hỏi</div><textarea id="h_q" rows="2"></textarea><div class="hint">Câu trả lời (ngắn)</div><textarea id="h_a" rows="2"></textarea>
 <div class="row">Loại <select id="h_t">${state.types.map(t=>`<option>${t}</option>`).join('')}</select> Khóa <input id="h_k" size="3"> Hành vi <select id="h_b"><option>answer</option><option>ask_clarify_or_multi_version</option><option>refuse</option></select></div></div>
 <div class="card"><div class="row">Tài liệu: <select id="h_dt"><option value="">mọi loại</option>${state.doc_types.map(d=>`<option>${d}</option>`).join('')}</select><input id="h_s" size="30" placeholder="tìm theo tiêu đề / mã"><button class="b" id="h_go">Tìm</button></div><div id="h_list" style="max-height:140px;overflow:auto"></div></div>
 <div class="card"><div class="row"><b id="dtitle"></b><span class="hint" id="dinfo"></span><button class="b" id="h_full">Toàn văn</button><span id="selinfo" class="hint">chưa chọn vùng</span><button class="b" id="s_add">+ Thêm vùng chọn làm span</button></div><div id="spans"></div><div id="doc"></div></div>
 <div class="row"><button class="b ok" id="h_save">Lưu câu hỏi</button></div>`;
 $('h_go').onclick=findDocs;findDocs();$('h_save').onclick=saveHuman}
async function findDocs(){const l=await api(`/api/docs?doc_type=${encodeURIComponent($('h_dt').value)}&q=${encodeURIComponent($('h_s').value)}`);$('h_list').innerHTML=l.map(d=>`<div class="it" style="cursor:pointer;padding:3px" data-d="${esc(d.doc_id)}"><span class="chip">${esc(d.doc_type)}</span> ${esc(d.title)}</div>`).join('');
 for(const e of $('h_list').querySelectorAll('.it'))e.onclick=async()=>{docv=await api(`/api/doc?doc_id=${e.dataset.d}&full=1`);cur={expected:addSpans};sel=null;repl=-1;window._scrolled=1;drawAdd()}}
function drawAdd(){cur.expected=addSpans;drawDoc();$('spans').innerHTML=addSpans.map((e,i)=>spanRow(e,i)).join('');bindAdd()}
function bindAdd(){const d=$('doc');d.onmouseup=()=>{const o=selOff(d);if(!o)return;sel=o;getSelection().removeAllRanges();$('selinfo').textContent=`vùng chọn [${o.s}-${o.e}]`;drawDoc()};
 $('s_add').onclick=()=>{if(!sel)return flash('Chưa chọn vùng',1);addSpans.push({doc_id:docv.doc_id,char_start:sel.s,char_end:sel.e,quote:docv_text(sel.s,sel.e)});sel=null;drawAdd()};$('h_full').onclick=()=>{}}
window.pickSpan=window.pickSpan;window.delSpan=i=>{if(mode==='add'){addSpans.splice(i,1);drawAdd()}else{cur.expected.splice(i,1);repl=-1;refreshSpans()}};
async function saveHuman(){const b=$('h_b').value;const r=await api('/api/add',{question:$('h_q').value,answer_ref:$('h_a').value,type:$('h_t').value,khoa:$('h_k').value.trim()||null,expected_behavior:b,reviewer:$('who').value,expected:b==='refuse'?[]:addSpans.map(e=>({doc_id:e.doc_id,char_start:e.char_start,char_end:e.char_end}))});
 if(!r.ok)return flash(r.loi,1);flash(`Đã lưu ${r.id} (trùng từ ${r.lexical_overlap})`);viewAdd()}
// ---- tổng kết
async function viewSum(){const s=await api('/api/summary');const T=['pending','accepted','edited','rejected','unsure'];
 $('main').innerHTML=`<div class="card"><b>Tổng ${s.total} câu</b> · ${esc(JSON.stringify(s.by_status))}<br><span class="hint">Đã chấp nhận: dev/test ${esc(JSON.stringify(s.split))} · hành vi ${esc(JSON.stringify(s.behavior))} · người viết ${s.human} · phụ thuộc khóa ${s.khoa_phu_thuoc}</span></div>
 <div class="card"><b>Trạng thái × doc_type</b><table><tr><th></th>${T.map(x=>`<th>${x}</th>`).join('')}</tr>${Object.entries(s.status_x_doctype).map(([d,c])=>`<tr><td>${esc(d)}</td>${T.map(x=>`<td>${c[x]||0}</td>`).join('')}</tr>`).join('')}</table></div>
 <div class="card"><b>Đã chấp nhận: type × doc_type</b><table><tr><th></th>${state.types.map(x=>`<th>${x}</th>`).join('')}</tr>${Object.entries(s.type_x_doctype_accepted).map(([d,c])=>`<tr><td>${esc(d)}</td>${state.types.map(x=>`<td>${c[x]||0}</td>`).join('')}</tr>`).join('')}</table></div>
 <div class="card"><b>Độ trùng từ</b> (trung bình ${s.overlap_mean}, trung vị ${s.overlap_median}; cao quá thì kết quả thiên về BM25)<table><tr><th>khoảng</th><th>số câu</th></tr>${s.overlap_hist.map((n,i)=>`<tr><td>${(i/10).toFixed(1)}–${((i+1)/10).toFixed(1)}</td><td>${n}</td></tr>`).join('')}</table></div>
 <div class="card"><b>Người duyệt</b> ${esc(JSON.stringify(s.reviewers))} <button class="b" id="exp">Xuất questions_summary.md</button> <span id="expm"></span></div>`;
 $('exp').onclick=async()=>{const r=await api('/api/summary/export',{});$('expm').textContent=r.ok?'Đã ghi '+r.file:r.loi}}
init();
</script></body></html>"""
