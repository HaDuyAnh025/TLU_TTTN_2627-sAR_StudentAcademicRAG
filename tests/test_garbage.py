"""Trang rác: phát hiện (>= 2 trong 4 điều kiện), chốt an toàn (Điều N / bảng hợp lệ), loại khỏi chunk, loại cả tài liệu khi còn <= 10% trang dùng được."""
from __future__ import annotations

import json

import yaml

from rag.chunking.garbage import has_valid_table, keep_reason, page_quality
from rag.chunking.loader import build_document
from rag.chunking.splitter import chunk_corpus

from conftest import make_clean

GARBAGE = "3 3\n1 E 1\n\n3 E | 1 E\n1 1 1\n1 5 2 5 | 7\n5 E\nI l 5 1\n5 I l I 1 1\n5 I I I 3 | 1 1\n1\n1 1 1 E\n155 E 2\nE N m"
REAL = ("Điều kiện để sinh viên được dự thi kết thúc học phần là phải tham dự đầy đủ các buổi học theo quy định của Nhà trường "
        "và hoàn thành các bài kiểm tra thường xuyên trong học kỳ.")
SIGN = "HIỆU TRƯỞNG\nNguyễn Văn A"


def test_real_text_is_not_garbage_and_grid_ocr_is_():
    q = page_quality(REAL)
    assert not q.is_garbage and q.n_cond == 0
    g = page_quality(GARBAGE)
    assert g.is_garbage and g.c1 and g.c2 and g.n_cond >= 2


def test_needs_at_least_two_conditions():
    # ít chữ (c2) nhưng nhiều từ tiếng Việt thật: bảng số liệu thật chỉ thỏa 1 điều kiện, không bị coi là rác
    table = "Môn học | 2.640.000 | 50% | 1.320.000 | 50% | 1.320.000\nTiếng Hàn các ngành không chuyên | 2.640.000 | 50% | 1.320.000"
    q = page_quality(table)
    assert q.c2 and not q.c1 and not q.is_garbage and q.n_cond == 1


def test_short_page_with_no_long_word_is_garbage():
    q = page_quality("1")  # trang chỉ có số trang
    assert q.c4 and q.is_garbage
    assert not page_quality("Chữ ký\n" + SIGN).is_garbage  # trang chữ ký thật có từ dài >= 4 chữ cái


def test_safety_catch_dieu_and_valid_table_are_never_garbage():
    assert page_quality(GARBAGE).is_garbage
    q = page_quality("Điều 5. " + GARBAGE)
    assert q.raw_garbage and q.giu_lai == "dieu" and not q.is_garbage
    tb = "| a | b | c |\n|---|---|---|\n| 1 | 2 | 3 |\n"
    q = page_quality(tb + GARBAGE)
    assert q.raw_garbage and q.giu_lai == "bang" and not q.is_garbage
    # bảng không hợp lệ (số cột không đều / thiếu dòng phân cách) thì KHÔNG được chốt giữ lại
    assert not has_valid_table("| a | b | c |\n|---|---|---|\n| 1 | 2 |\n") and not has_valid_table("| a | b |\n| 1 | 2 |\n")
    assert page_quality("| a | b | c |\n|---|---|---|\n| 1 | 2 |\n" + GARBAGE).is_garbage
    assert keep_reason("Điều 12") == "dieu" and keep_reason("không có gì") is None


def test_build_document_drops_garbage_pages_and_keeps_text_otherwise():
    data = make_clean([(REAL, "text_layer"), (GARBAGE, "ocr"), (REAL + " Trang ba.", "text_layer")], file="t.pdf")
    full = build_document(data)
    assert full.dropped_pages == [] and len(full.spans) == 3
    doc = build_document(data, drop_garbage=True)
    assert doc.dropped_pages == [2] and doc.n_pages == 3 and [s.page for s in doc.spans] == [1, 3]
    assert GARBAGE[:6] not in doc.text and "Trang ba." in doc.text
    clean = make_clean([(REAL, "text_layer"), (REAL + " Hai.", "text_layer")], file="u.pdf")
    assert build_document(clean, drop_garbage=True).text == build_document(clean).text  # không có trang rác: văn bản y nguyên


def _run(tmp_path, pages_by_doc, **meta_over):
    clean = tmp_path / "clean"
    clean.mkdir()
    for name, pages in pages_by_doc.items():
        (clean / f"{name}.json").write_text(json.dumps(make_clean(pages, file=f"{name}.pdf")), encoding="utf-8")
    docs = {"docs": {n: {"file": f"{n}.pdf", "doc_type": "thong_bao", "title": "t", "bac_dao_tao": "dai_hoc", "status": "hieu_luc", **meta_over}
                     for n in pages_by_doc}}
    (tmp_path / "doc_meta.yaml").write_text(yaml.safe_dump(docs, allow_unicode=True), encoding="utf-8")
    out = tmp_path / "out"
    chunk_corpus("all", out_dir=out, clean_dir=clean, doc_meta_path=tmp_path / "doc_meta.yaml")
    rd = lambda f: [json.loads(l) for l in (out / "chunks" / f).open(encoding="utf-8")]  # noqa: E731
    return out, rd


def test_chunking_skips_garbage_pages_and_records_them(tmp_path):
    pages = [(REAL, "text_layer"), (GARBAGE, "ocr"), (REAL + " Trang ba.", "text_layer")]
    out, rd = _run(tmp_path, {"a": pages})
    for f in ("c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl"):
        rows = rd(f)
        assert rows and all(r["metadata"]["trang_bi_loai"] == [2] for r in rows)
        assert not any(GARBAGE[:6] in r["content"] for r in rows)
        assert all(r["metadata"]["page_start"] != 2 and r["metadata"]["page_end"] != 2 for r in rows)  # không chunk nào đi qua trang 2
    assert (out / "docs" / "a.txt").read_text(encoding="utf-8") == build_document(make_clean(pages, file="a.pdf"), drop_garbage=True).text
    assert "2" in (out / "chunks" / "garbage_dropped.csv").read_text(encoding="utf-8-sig")


def test_document_with_at_most_10_percent_usable_pages_is_excluded_as_garbage(tmp_path):
    bad = {"bad": [(REAL, "text_layer")] + [(GARBAGE, "ocr")] * 10,        # 1/11 dùng được (< 10%): loại cả tài liệu
           "ok": [(REAL, "text_layer")] + [(GARBAGE, "ocr")] * 8}           # 1/9 dùng được (11%): giữ lại
    out, rd = _run(tmp_path, bad)
    for f in ("c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl"):
        assert {r["metadata"]["doc_id"] for r in rd(f)} == {"ok"}                  # tài liệu toàn rác không vào đầu vào embedding
    ex = rd("excluded_chunks.jsonl")
    assert ex and {r["metadata"]["doc_id"] for r in ex} == {"bad"} and {r["metadata"]["excluded_reason"] for r in ex} == {"garbage"}
    assert {r["config"] for r in ex} == {"c1", "c2", "c3"}
    assert all(p["parent_id"].startswith("ok") for p in rd("c3_parents.jsonl"))   # không có parent của tài liệu bị loại
    assert all(r["metadata"]["in_scope"] for r in ex)                              # lý do loại là garbage, không phải ngoài phạm vi
    assert json.loads((out / "chunks" / "stats.json").read_text(encoding="utf-8"))["in_scope"]["configs"]["c2"]["docs"] == 1


def test_out_of_scope_excluded_chunks_have_reason(tmp_path):
    out, rd = _run(tmp_path, {"a": [(REAL, "text_layer")]}, in_scope=False)
    ex = rd("excluded_chunks.jsonl")
    assert ex and {r["metadata"]["excluded_reason"] for r in ex} == {"out_of_scope"} and not rd("c2_chunks.jsonl")
