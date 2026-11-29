"""Nhập đề xuất (xlsx/csv), xác nhận đề xuất trong UI, expected_match=any trong bộ chấm. Không cần mạng."""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.evaluation import retrieval_eval as E  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402
from rag.evaluation import testset_ui as U  # noqa: E402

D1 = "Điều 9. Sinh viên bị cảnh báo 3 lần liên tiếp thì buộc thôi học."
D2 = "Điều 9. Sinh viên bị cảnh báo 03 lần liên tiếp thì buộc thôi học."


@pytest.fixture
def store(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "v25.txt").write_text(D1, encoding="utf-8")
    (docs / "v26.txt").write_text(D2, encoding="utf-8")
    monkeypatch.setattr(T, "DOCS_DIR", docs)
    T.clear_doc_cache()
    sp = lambda d, t: {"doc_id": d, "char_start": 0, "char_end": len(t), "quote": t}  # noqa: E731
    rows = [T.new_question(id="q1", question="Bị cảnh báo mấy lần thì buộc thôi học?", doc_type="quy_che", expected_behavior="ask_clarify_or_multi_version",
                           expected=[sp("v25", D1), sp("v26", D2)], answer_ref="3 lần"),
            T.new_question(id="q2", question="Câu về khóa 39?", doc_type="quy_che", expected=[sp("v26", D2)], user_ctx={"khoa": 40}),
            T.new_question(id="q3", question="Câu loại?", doc_type="quy_che", expected=[sp("v26", D2)]),
            T.new_question(id="q4", question="Câu chưa đụng", doc_type="quy_che", expected=[sp("v26", D2)])]
    T.save_questions(rows, tmp_path / "q.jsonl")
    st = U.Store(tmp_path / "q.jsonl", tmp_path / "log.jsonl", tmp_path / "ui", docs_dir=docs, reviewer="Lan", doc_meta={})
    yield st
    T.clear_doc_cache()


def write_csv(path, rows, cols):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


COLS = ["id", "de_xuat", "cau_hoi_moi", "dap_an_moi", "expected_behavior_moi", "user_ctx_khoa_moi", "ly_do"]


def test_import_does_not_change_status_or_content_and_reports_errors(store, tmp_path):
    f = tmp_path / "s.csv"
    write_csv(f, [{"id": "q1", "de_xuat": "Sửa", "dap_an_moi": "(giữ nguyên)", "expected_behavior_moi": "answer", "ly_do": "cùng nội dung"},
                  {"id": "q2", "de_xuat": "Sửa", "user_ctx_khoa_moi": "39"},
                  {"id": "q3", "de_xuat": "Loại", "ly_do": "khong_thuc_te"},
                  {"id": "q99", "de_xuat": "Loại"}, {"id": "q4", "de_xuat": "Bậy bạ"}, {"id": "q4", "expected_behavior_moi": "xxx", "de_xuat": "Sửa"}], COLS)
    before = {r["id"]: (r["question"], r["expected_behavior"], r["review"]["status"]) for r in store.rows}
    r = store.import_suggestions(f, "chatbot")
    assert r["imported"] == 3 and [e["id"] for e in r["errors"]] == ["q99", "q4", "q4"]
    assert {x["id"]: (x["question"], x["expected_behavior"], x["review"]["status"]) for x in T.load_questions(store.qpath)} == before   # không đổi gì
    sg = store.by_id("q1")["suggestion"]
    assert sg["source"] == "chatbot" and sg["action"] == "edit" and sg["expected_behavior_moi"] == "answer" and sg["dap_an_moi"] == "" and not sg["override"]
    assert store.by_id("q2")["suggestion"]["user_ctx_khoa_moi"] == 39


def test_override_file_replaces_first_and_is_not_overwritten_by_later_non_override(store, tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    write_csv(a, [{"id": "q3", "de_xuat": "Sửa", "ly_do": "chatbot"}], COLS)
    write_csv(b, [{"id": "q3", "de_xuat": "Loại", "ly_do": "người duyệt"}], COLS)
    store.import_suggestions(a, "chatbot")
    r = store.import_suggestions(b, "nguoi_duyet_ghi_de")
    assert r["replaced"] == 1 and store.by_id("q3")["suggestion"]["action"] == "reject" and store.by_id("q3")["suggestion"]["override"]
    r2 = store.import_suggestions(a, "chatbot")          # nhập lại file 1 sau file 2: không được ghi đè
    assert r2["kept_override"] == 1 and r2["imported"] == 0 and store.by_id("q3")["suggestion"]["ly_do"] == "người duyệt"


def test_apply_suggestion_changes_behavior_khoa_and_marks_any_match(store, tmp_path):
    f = tmp_path / "s.csv"
    write_csv(f, [{"id": "q1", "de_xuat": "Sửa", "expected_behavior_moi": "answer", "ly_do": "các phiên bản cùng nội dung"},
                  {"id": "q2", "de_xuat": "Sửa", "user_ctx_khoa_moi": "39"}, {"id": "q3", "de_xuat": "Loại", "ly_do": "khong_thuc_te"}], COLS)
    store.import_suggestions(f, "chatbot")
    assert store.by_id("q1")["review"]["status"] == "pending"          # nhập xong vẫn chưa duyệt
    assert store.apply_suggestion("q1", "Lan")["status"] == "edited"
    q1 = store.by_id("q1")
    assert q1["expected_behavior"] == "answer" and q1["expected_match"] == "any" and len(q1["expected"]) == 2 and q1["suggestion"]["applied_by"] == "Lan"
    store.apply_suggestion("q2", "Lan")
    assert store.by_id("q2")["user_ctx"]["khoa"] == 39 and "expected_match" not in store.by_id("q2")
    assert store.apply_suggestion("q3", "Lan")["status"] == "rejected" and store.by_id("q3")["review"]["note"] == "khac: khong_thuc_te"
    with pytest.raises(ValueError, match="không có đề xuất"):
        store.apply_suggestion("q4", "Lan")
    assert [x["id"] for x in store.queue("llm", status="pending") if x["de_xuat"]] == []


def test_import_xlsx_and_missing_source(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["id", "de_xuat_chatbot", "expected_behavior_moi", "user_ctx_khoa_moi"])
    ws.append(["q1", "Không chắc", None, 38.0])
    wb.save(tmp_path / "s.xlsx")
    rows = U.read_table(tmp_path / "s.xlsx")
    assert rows[0]["id"] == "q1" and U.parse_suggestion(rows[0], "x")["action"] == "unsure" and U.parse_suggestion(rows[0], "x")["user_ctx_khoa_moi"] == 38


def test_eval_any_match_counts_hit_when_any_version_span_is_covered():
    ix = E.ChunkIndex()
    ix.chunks = {"c": {"doc_id": "v25", "cs": 0, "ce": 100, "elen": 100, "parent": None, "content": None}}
    spans = [{"doc_id": "v25", "char_start": 0, "char_end": 100, "quote": "a"}, {"doc_id": "v26", "char_start": 0, "char_end": 100, "quote": "b"}]
    strict = E.score_question({"expected": spans}, ["c"], [{"id": "c", "parent": False, "truncated": False, "text": "t"}], ix)
    anym = E.score_question({"expected": spans, "expected_match": "any"}, ["c"], [{"id": "c", "parent": False, "truncated": False, "text": "t"}], ix)
    assert strict["recall@5"] == 0.5 and strict["recall@budget"] == 0.5          # mặc định: phải phủ cả 2 span
    assert anym["recall@5"] == 1.0 and anym["recall@1"] == 1.0 and anym["recall@budget"] == 1.0
    miss = E.score_question({"expected": spans, "expected_match": "any"}, [], [], ix)
    assert miss["recall@5"] == 0.0 and miss["recall@budget"] == 0.0


def test_multi_sheet_import_later_sheet_overrides_and_clear(store, tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    a = wb.active
    a.title = "B2"
    a.append(["id", "de_xuat", "muc_do_tin_cay", "ghi_chu"])
    a.append(["q1", "Chấp nhận", "cao", "ban đầu"])
    b = wb.create_sheet("B1_cap_nhat")
    b.append(["id", "de_xuat", "ghi_chu"])
    b.append(["q1", "Loại", "cập nhật"])
    wb.save(tmp_path / "m.xlsx")
    assert store.import_suggestions(tmp_path / "m.xlsx", "x")["sheets"] == {"B2": 1}                  # mặc định: sheet đầu
    r = store.import_suggestions(tmp_path / "m.xlsx", "x", "all")
    assert r["sheets"] == {"B2": 1, "B1_cap_nhat": 1} and r["replaced"] == 2
    sg = store.by_id("q1")["suggestion"]
    assert sg["action"] == "reject" and sg["ly_do"] == "cập nhật"
    with pytest.raises(ValueError, match="không có sheet"):
        store.import_suggestions(tmp_path / "m.xlsx", "x", "khong_co")
    assert store.clear_suggestions() == 1 and "suggestion" not in store.by_id("q1")


def test_block_confirm_until_span_chosen_or_edited_and_bac_moi(store, tmp_path):
    f = tmp_path / "s.csv"
    write_csv(f, [{"id": "q2", "de_xuat": "Sửa", "user_ctx_bac_moi": "lien_thong", "ly_do": "CHỌN LẠI SPAN: span hiện tại sai; THÊM MỐC khóa"},
                  {"id": "q3", "de_xuat": "Sửa", "user_ctx_bac_moi": "tien_si", "ly_do": "x"}],
              COLS + ["user_ctx_bac_moi"])
    r = store.import_suggestions(f, "chatbot")
    assert [e["id"] for e in r["errors"]] == ["q3"]                      # bậc không hợp lệ
    assert store.by_id("q2")["suggestion"]["canh_bao"] == [] and not store.by_id("q2")["suggestion"]["bat_chon_span"]   # chatbot: không xét từ khóa
    store.import_suggestions(f, "nguoi_duyet_ghi_de")
    sg = store.by_id("q2")["suggestion"]
    assert sg["bat_chon_span"] and sg["canh_bao"] == ["CHỌN LẠI SPAN", "THÊM MỐC"]
    with pytest.raises(ValueError, match="CHỌN"):
        store.apply_suggestion("q2", "Lan")                              # span chưa sửa so với lúc nhập
    assert store.by_id("q2")["review"]["status"] == "pending"
    with pytest.raises(ValueError, match="chưa có span"):
        store.apply_suggestion("q2", "Lan", expected=[])
    e = store.by_id("q2")["expected"][0]
    res = store.apply_suggestion("q2", "Lan", expected=[{"doc_id": e["doc_id"], "char_start": e["char_start"], "char_end": e["char_end"] - 3}])
    assert res["status"] == "edited" and store.by_id("q2")["user_ctx"]["bac_dao_tao"] == "lien_thong"


def test_auto_checks_flag_student_list_tables_and_duplicate_docs(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "drive-1ICvAA.txt").write_text("Thông báo\n| STT | Họ tên |\n|---|---|\n| 1 | Nguyễn Văn A |\n", encoding="utf-8")
    (docs / "old.txt").write_text("Lịch\n| Ca 4 | 13h30 |\n", encoding="utf-8")
    (docs / "new.txt").write_text("Lịch mới\nGhi chú\n| Ca 4 | 13h30 |\n", encoding="utf-8")
    monkeypatch.setattr(T, "DOCS_DIR", docs)
    T.clear_doc_cache()
    t1 = (docs / "drive-1ICvAA.txt").read_text(encoding="utf-8")
    t2 = (docs / "old.txt").read_text(encoding="utf-8")
    sp = lambda d, t, a: {"doc_id": d, "char_start": t.index(a), "char_end": t.index(a) + len(a), "quote": a}  # noqa: E731
    rows = [T.new_question(id="a", expected=[sp("drive-1ICvAA", t1, "| 1 | Nguyễn Văn A |")]), T.new_question(id="b", expected=[sp("drive-1ICvAA", t1, "Thông báo")]),
            T.new_question(id="c", expected=[sp("old", t2, "| Ca 4 | 13h30 |")]), T.new_question(id="d", expected=[sp("old", t2, "Lịch")])]
    T.save_questions(rows, tmp_path / "q.jsonl")
    st = U.Store(tmp_path / "q.jsonl", tmp_path / "log.jsonl", tmp_path / "ui", docs_dir=docs, doc_meta={})
    rep = st.run_auto_checks({"danh_sach_sv_prefixes": ["drive-1ICv"], "trung_voi": [{"bo": "old", "giu": "new"}]})
    assert rep["danh_sach_sv"] == ["a"] and rep["chuyen_span"] == ["c", "d"] or rep["chuyen_span"] == ["c"]
    c = st.by_id("c")["auto_check"]["chuyen_span"][0]["den"]
    assert c["doc_id"] == "new" and c["quote"] == "| Ca 4 | 13h30 |"
    assert "auto_check" not in st.by_id("b") and st.by_id("a")["review"]["status"] == "pending"   # chỉ báo, không đổi gì
    T.clear_doc_cache()


def test_reject_suggestion_is_never_blocked_by_choose_span(store, tmp_path):
    f = tmp_path / "s.csv"
    write_csv(f, [{"id": "q3", "de_xuat": "Loại", "ly_do": "CHỌN SPAN nhưng loại câu"}], COLS)
    store.import_suggestions(f, "nguoi_duyet_ghi_de")
    assert not store.by_id("q3")["suggestion"]["bat_chon_span"]
    assert store.apply_suggestion("q3", "Lan")["status"] == "rejected"


def test_queue_search_by_id_and_filter_unapplied_suggestions(store):
    store.review("q3", "reject", "Lan", {"reason": "khac"})
    ids = lambda **kw: [x["id"] for x in store.queue(**kw)]  # noqa: E731
    assert "q3" not in ids(status="pending") and ids(q="q3") == ["q3"] and ids(q="Q3", status="pending") == ["q3"]   # tìm theo id bỏ lọc trạng thái
    assert ids(q="khóa 39") == ["q2"]                                                                                # tìm theo chữ trong câu hỏi
    r = store.by_id("q4")
    r["suggestion"] = {"source": "x", "action": "edit", "time": "t"}
    store.by_id("q2")["suggestion"] = {"source": "x", "action": "edit", "time": "t", "applied_by": "Lan"}
    store.save()
    assert ids(status="sug") == ["q4"]
