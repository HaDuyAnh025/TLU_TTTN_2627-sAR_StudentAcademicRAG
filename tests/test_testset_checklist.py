"""Checklist duyệt: sinh yêu cầu riêng từng câu, không đổi trạng thái."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.evaluation import review_checklist as RC  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402

META = {"A": {"title": "Quy chế 2025", "khoa_tu": 38, "khoa_den": 38, "status": "hieu_luc", "issued_date": "2025-09-11", "doc_type": "quy_che"},
        "B": {"title": "Lịch thi học kỳ I năm học 2025 - 2026", "khoa_tu": None, "khoa_den": None, "status": "hieu_luc", "doc_type": "lich_thi"}}


def q(**kw):
    base = dict(id="q1", question="Em thi ca nào?", doc_type="lich_thi", type="tra_bang", answer_ref="Ca 3 lúc 11h00",
                expected=[{"doc_id": "B", "char_start": 0, "char_end": 9, "quote": "Ca 3 11h00"}], flags=[], lexical_overlap=0.7)
    base.update(kw)
    return T.new_question(**base)


def test_checks_are_specific_to_each_question():
    chk, title, ver = RC.checks_for(q(question="Theo thông báo này em thi ca nào?", answer_ref="Ca 4 lúc 11h00"), META, {}, [])
    kinds = dict(chk)
    assert "'này'" in kinds["deictic"] and "học kỳ I" in kinds["thieu_moc"] and "2025-2026" in kinds["thieu_moc"]
    assert "overlap" in kinds and "span_du" in kinds and "so_khong_co" in kinds and "'4'" in kinds["so_khong_co"]
    assert title.startswith("Lịch thi")
    ok = RC.checks_for(q(question="Lịch thi học kỳ I năm học 2025 - 2026 em thi ca nào?", lexical_overlap=0.2, answer_ref="Ca 3"), META, {}, [])[0]
    assert [k for k, _ in ok] == ["span_du"]            # câu sạch chỉ còn yêu cầu chung


def test_version_check_marks_wrong_version():
    qq = q(doc_type="quy_che", user_ctx={"khoa": 36}, question="Một kỳ đăng ký tối đa mấy tín chỉ?", lexical_overlap=0.1,
           expected=[{"doc_id": "A", "char_start": 0, "char_end": 5, "quote": "25"}], answer_ref="25")
    txt = dict(RC.checks_for(qq, META, {"2025": "A"}, [])[0])["phien_ban"]
    assert "Quy chế 2024" in txt and "Quy chế 2025" in txt and txt.endswith("SAI")


def test_build_rows_order_and_does_not_touch_status(tmp_path):
    rows_in = [q(id="q2", doc_type="quy_che"), q(id="q1"), q(id="q3", in_scope=False, expected_behavior="refuse", doc_type="ngoai_pham_vi", expected=[])]
    before = [r["review"]["status"] for r in rows_in]
    rows = RC.build_rows(rows_in, META)
    assert [r["buoi"] for r in rows] == [1, 3, 3] and [r["stt"] for r in rows] == [1, 1, 2]
    assert [r["review"]["status"] for r in rows_in] == before
    RC.write_xlsx(rows, tmp_path / "c.xlsx")
    RC.write_md(rows, tmp_path / "c.md")
    from openpyxl import load_workbook
    wb = load_workbook(tmp_path / "c.xlsx")
    assert wb.sheetnames == ["Duyệt", "Huong_dan", "Tong_ket"] and wb["Duyệt"].freeze_panes == "A2" and wb["Duyệt"].data_validations.dataValidation
