"""Kiểm tự động sau duyệt và nhập câu người viết. Không cần mạng."""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.evaluation import testset as T  # noqa: E402
from rag.evaluation import testset_checks as C  # noqa: E402
from rag.evaluation import testset_ui as U  # noqa: E402

TXT = "Điều 5. Mức phạt 200 nghìn đồng.\n| Họ và tên | Mã sinh viên |\n| --- | --- |\n| A | A12345 |\n| B | A23456 |\nHết."


@pytest.fixture
def docs(tmp_path, monkeypatch):
    d = tmp_path / "docs"
    d.mkdir()
    for n in ("ok", "ngoai", "trung"):
        (d / f"{n}.txt").write_text(TXT, encoding="utf-8")
    monkeypatch.setattr(T, "DOCS_DIR", d)
    T.clear_doc_cache()
    yield d
    T.clear_doc_cache()


def sp(doc, s, e):
    return {"doc_id": doc, "char_start": s, "char_end": e, "quote": TXT[s:e]}


def q(i, st="accepted", **kw):
    base = dict(id=i, question="Mức phạt là bao nhiêu?", expected_behavior="answer", answer_ref="200 nghìn đồng", expected=[sp("ok", 0, 33)],
                review={"status": st, "reviewer": "x", "time": "", "note": ""})
    base.update(kw)
    return T.new_question(**base)


def test_checks(docs):
    meta = {"ok": {"in_scope": True}, "ngoai": {"in_scope": False}, "trung": {"in_scope": True, "trung_voi": "ok"}}
    pii_s = TXT.index("| Họ")
    rows = [q("good"),
            q("rej", st="rejected", expected=[]),
            q("nospan", expected=[]),
            q("badquote", expected=[{**sp("ok", 0, 33), "quote": "khác hẳn"}]),
            q("oos", expected=[sp("ngoai", 0, 33)]),
            q("dup", expected=[sp("trung", 0, 33)]),
            q("pii", expected=[sp("ok", pii_s, pii_s + 20)], answer_ref=""),
            q("deictic", question="Văn bản này quy định gì?"),
            q("num", answer_ref="Phạt 300 nghìn đồng"),
            q("ref", expected_behavior="refuse"),
            q("clar", expected_behavior="ask_clarify_or_multi_version")]
    res = C.run_checks(rows, meta)
    ids = {k: sorted({x["id"] for x in v}) for k, v in res.items()}
    assert ids["quote"] == ["badquote", "nospan"]
    assert ids["doc_loai"] == ["dup", "oos", "pii"]
    assert ids["chi_dan"] == ["deictic"]
    assert ids["so_dap_an"] == ["num"]
    assert ids["refuse_span"] == ["ref"]
    assert ids["clarify_1doc"] == ["clar"]


def test_stats_khoa():
    rows = [q("a", user_ctx={"khoa": 38}), q("b", expected_behavior="ask_clarify_or_multi_version"), q("c", st="rejected", user_ctx={"khoa": 1}), q("d", st="unsure")]
    s = C.stats(rows)
    assert s["phu_thuoc_khoa"] == ["a", "b"] and s["status"]["Không chắc"] == 1 and s["con_dung"] == 3


def test_import_human(tmp_path, docs):
    p = tmp_path / "h.csv"
    with p.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["cau_hoi", "dap_an", "expected_behavior", "user_ctx_khoa", "ghi_chu"])
        w.writerow(["Em bị trễ hạn nộp học phí thì sao?", "Nộp muộn bị phạt", "answer", "38", "từ SV"])
        w.writerow(["Hôm nay thời tiết thế nào?", "", "refuse", "", ""])
        w.writerow(["Em bị trễ hạn  nộp học phí thì sao?", "", "answer", "", ""])  # trùng chữ
        w.writerow(["Ngắn", "", "answer", "", ""])
        w.writerow(["Khóa nào cũng được không?", "", "bay", "", ""])
    T.save_questions([q("q1")], tmp_path / "q.jsonl")
    st = U.Store(tmp_path / "q.jsonl", tmp_path / "log.jsonl", tmp_path / "ui", docs_dir=docs, reviewer="", doc_meta={})
    r = st.import_human(p)
    assert r["imported"] == 2 and r["bo_qua_trung"] == 1 and len(r["errors"]) == 2 and r["ids"] == ["qh_001", "qh_002"]
    rows = {x["id"]: x for x in T.load_questions(tmp_path / "q.jsonl")}
    a = rows["qh_001"]
    assert a["source"] == "human" and a["review"]["status"] == "pending" and a["expected"] == [] and a["user_ctx"]["khoa"] == 38 and a["review"]["note"] == "từ SV"
    assert rows["qh_002"]["in_scope"] is False and rows["qh_002"]["expected_behavior"] == "refuse"
    assert st.import_human(p)["imported"] == 0
