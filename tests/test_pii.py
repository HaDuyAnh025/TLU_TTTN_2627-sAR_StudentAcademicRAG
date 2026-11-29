"""PII: loại vùng bảng danh sách cá nhân khỏi chunk (không đổi offset), che email ngoài @thanglong.edu.vn, cổng kiểm."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from rag.chunking.loader import build_document
from rag.chunking.pii import complement, is_pii_header, mask_emails, pii_table_regions
from rag.chunking.procedural import filter_document
from rag.chunking.splitter import chunk_corpus

from conftest import make_clean

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pii_gate  # noqa: E402

BODY = ("Thông báo này hướng dẫn việc thực hiện khóa luận tốt nghiệp trong học kỳ và nêu rõ các mốc thời gian sinh viên phải tuân thủ. "
        "Sinh viên nộp bản thảo đúng hạn cho giáo viên hướng dẫn.\n\n")
TABLE = ("| STT | Họ và tên | Mã sinh viên | Giáo viên hướng dẫn | Cách thức liên hệ |\n|---|---|---|---|---|\n"
         "| 1 | NGUYỄN VĂN AN | A12345 | Trần Thị Bình | binhtt@thanglong.edu.vn Phone: 0912 345 678 |\n"
         "| 2 | LÊ THỊ CÚC | A23456 | Trần Thị Bình | cuc.le@gmail.com Phone: 0987 654 321 |")
AFTER = "\n\nSau bảng danh sách là phần hướng dẫn nộp hồ sơ tại Phòng Đào tạo, liên hệ qua email p.daotao@thanglong.edu.vn khi cần."


def test_header_detection():
    assert is_pii_header("| STT | Họ và tên | Mã sinh viên | GVHD |") and is_pii_header("| STT | Họ và tên | MSV | Cách thức liên hệ |")
    assert is_pii_header("| Họ tên | Cách thức liên hệ |")
    assert not is_pii_header("| STT | Họ và tên | Ngày sinh |") and not is_pii_header("| Mã học phần | Tên học phần |")


def test_regions_cover_whole_table_only():
    text = BODY + TABLE + AFTER
    (a, b), = pii_table_regions(text)
    assert text[a:b].startswith("| STT | Họ và tên") and text[a:b].endswith("0987 654 321 |")
    assert pii_table_regions(BODY + "| Mã học phần | Tên học phần |\n|---|---|\n| A1 | x |" + AFTER) == []


def test_continuation_rows_on_next_page_are_also_excluded():
    p0 = BODY + TABLE
    p1 = "| 3 | PHẠM VĂN DŨNG | A34567 | Trần Thị Bình | 0933 111 222 |\n| 4 | HOÀNG THỊ EM | A45678 | Trần Thị Bình | 0944 222 333 |"
    doc = build_document(make_clean([(p0, "text_layer"), (p1, "text_layer")], file="t.pdf"))
    regs = pii_table_regions(doc.text)
    covered = "".join(doc.text[a:b] for a, b in regs)
    assert "A34567" in covered and "A45678" in covered and "A12345" in covered


def test_mask_emails_same_length_keeps_thanglong():
    t = "Liên hệ: cuc.le@gmail.com hoặc daotao@thanglong.edu.vn hoặc x@st.hust.edu.vn."
    m = mask_emails(t)
    assert len(m) == len(t) and "daotao@thanglong.edu.vn" in m and "gmail" not in m and "hust" not in m
    assert m.count("*") == len("cuc.le@gmail.com") + len("x@st.hust.edu.vn")


def test_filter_document_drops_region_with_label_and_keeps_offsets():
    text = BODY + TABLE + AFTER
    fr = filter_document(text, exclude_pii=True)
    assert "A12345" not in fr.ftext and "Sau bảng danh sách" in fr.ftext and any(lab == "excluded_pii" for _, _, lab in fr.removed)
    i = text.index("Sau bảng danh sách")
    j = fr.ftext.index("Sau bảng danh sách")
    assert fr.to_doc(j, j + 10) == (i, i + 10)  # offset theo văn bản gốc giữ nguyên
    assert "A12345" in filter_document(text).ftext  # mặc định không lọc


def _run(tmp_path, text, name="a"):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / f"{name}.json").write_text(json.dumps(make_clean([(text, "text_layer")], file=f"{name}.pdf")), encoding="utf-8")
    docs = {"docs": {name: {"file": f"{name}.pdf", "doc_type": "thong_bao", "title": "t", "bac_dao_tao": "dai_hoc", "status": "hieu_luc"}}}
    (tmp_path / "doc_meta.yaml").write_text(yaml.safe_dump(docs, allow_unicode=True), encoding="utf-8")
    out = tmp_path / "out"
    chunk_corpus("all", out_dir=out, clean_dir=clean, doc_meta_path=tmp_path / "doc_meta.yaml")
    return out, lambda f: [json.loads(l) for l in (out / "chunks" / f).open(encoding="utf-8")]


def test_chunks_exclude_pii_region_and_keep_other_offsets(tmp_path):
    text = BODY + TABLE + AFTER
    out, rd = _run(tmp_path, text)
    doc = build_document(make_clean([(text, "text_layer")], file="a.pdf"), mask_pii=True)
    for f in ("c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl"):
        rows = rd(f)
        blob = "\n".join(r["content"] + r["embed_text"] for r in rows)
        assert rows and "A12345" not in blob and "0912 345 678" not in blob and "cuc.le" not in blob and "NGUYỄN VĂN AN" not in blob
        assert "p.daotao@thanglong.edu.vn" in blob and "Phòng Đào tạo" in blob  # email phòng ban và phần còn lại giữ
        for r in rows:  # offset không đổi: nội dung chunk chính là đoạn văn bản gốc (đã che email, cùng độ dài)
            m = r["metadata"]
            if f == "c1_chunks.jsonl":
                assert doc.text[m["char_start"]:m["char_end"]] == r["content"]
    assert (out / "docs" / "a.txt").read_text(encoding="utf-8") == doc.text and len(doc.text) == len(text)
    assert pii_gate.run(out / "chunks") == {}  # cổng kiểm đạt


def test_gate_fails_when_pii_chunks_remain(tmp_path):
    d = tmp_path / "chunks"
    d.mkdir()
    bad = {"chunk_id": "x::1", "embed_text": TABLE, "content": TABLE, "metadata": {"doc_id": "x", "in_scope": True}}
    ok = {"chunk_id": "y::1", "embed_text": "Liên hệ 0912 345 678 (thầy Nguyễn Văn An).", "content": "", "metadata": {"doc_id": "y", "in_scope": True}}
    out_scope = {**bad, "chunk_id": "z::1", "metadata": {"doc_id": "z", "in_scope": False}}
    (d / "c2_chunks.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in (bad, ok, out_scope)), encoding="utf-8")
    res = pii_gate.run(d)
    kinds = res["c2_chunks.jsonl"]
    assert "bang_ho_ten_ma_sv" in kinds and "sdt_ca_nhan_kem_ma_sv" in kinds and "email_ca_nhan" in kinds
    assert all(i.startswith("x::") for ids in kinds.values() for i in ids)  # SĐT cán bộ không kèm mã SV, và chunk ngoài phạm vi: không bị tính
    assert complement([(2, 5)], 10) == [(0, 2), (5, 10)]


def test_fragment_with_data_row_first_and_long_cell_header():
    from rag.chunking.pii import is_pii_header, pii_table_regions
    txt = ("| STT | Họ và tên | Mã sinh viên | GVHD |\n|---|---|---|---|\n| 1 | An | A40001 | X |\n\n"
           "| 8 | Bình | A41747 | Y |\n|---|---|---|---|\n| 9 | Chi | A41748 | Z |\n\n"
           "| STT | Nội dung | Hạn | Ghi chú |\n|---|---|---|---|\n| 1 | Nộp bài | 1/1 | |\n")
    regs = pii_table_regions(txt)
    assert len(regs) == 2 and "Nộp bài" not in txt[regs[1][0]:regs[1][1]]
    assert not is_pii_header("| Chủ tài khoản: ... Nội dung nộp: MSV Họ và tên Nộp HP k3n3 | | |")
