"""Phát hiện trang rác trên văn bản đã ghép (clean/ + table_vlm/ + fixes). Chỉ đọc; ghi data/processed/garbage_pages.csv và page_quality_all.csv.

  python scripts/detect_garbage_pages.py
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.chunking.garbage import page_quality, vi_dictionary  # noqa: E402
from rag.chunking.loader import iter_documents  # noqa: E402
from rag.chunking.metadata import load_doc_metas  # noqa: E402
from rag.config import chunking_config  # noqa: E402

FIELDS = ["doc_id", "trang", "route", "so_ky_tu", "so_token", "ti_le_token_1_ky_tu", "ti_le_chu", "ti_le_tu_dien", "ti_le_chu_so",
          "c1_token_1_ky_tu", "c2_it_chu", "c3_it_tu_dien", "c4_ngan_khong_tu_dai", "so_dieu_kien", "rac_truoc_chot_an_toan", "chot_an_toan_giu_lai", "rac", "doc_type", "in_scope", "bac_dao_tao",
          "120_ky_tu_dau"]


def main() -> None:
    cfg = chunking_config()
    P = cfg["paths"]
    metas = load_doc_metas(P["doc_meta"], P["manifest"])
    dic = vi_dictionary()
    rows = []
    for doc in iter_documents(P["clean_dir"], None, P["table_vlm_dir"], fixes_path=P["table_vlm_fixes"]):
        m = metas.get(doc.doc_id)
        if m is None or m.trung_voi:
            continue
        for i, sp in enumerate(doc.spans):
            t = doc.text[sp.start:sp.end]
            q = page_quality(t, dic)
            r = lambda x: "" if x is None else round(x, 3)  # noqa: E731
            rows.append({"doc_id": doc.doc_id, "trang": sp.page if sp.page is not None else i + 1, "route": sp.route, "so_ky_tu": q.n_chars,
                         "so_token": q.n_tokens, "ti_le_token_1_ky_tu": r(q.single_ratio), "ti_le_chu": r(q.letter_ratio), "ti_le_tu_dien": r(q.dict_ratio),
                         "ti_le_chu_so": r(q.digit_ratio), "c1_token_1_ky_tu": q.c1, "c2_it_chu": q.c2, "c3_it_tu_dien": q.c3,
                         "c4_ngan_khong_tu_dai": q.c4, "so_dieu_kien": q.n_cond, "rac_truoc_chot_an_toan": q.raw_garbage, "chot_an_toan_giu_lai": q.giu_lai or "", "rac": q.is_garbage, "doc_type": m.doc_type, "in_scope": m.in_scope,
                         "bac_dao_tao": "+".join(m.bac_dao_tao), "120_ky_tu_dau": " ".join(t.split())[:120]})
    out = P["out_dir"]
    for name, sel in (("page_quality_all.csv", rows), ("garbage_pages.csv", [r for r in rows if r["rac"]])):
        with (out / name).open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(sel)
    kept = [r for r in rows if r["rac_truoc_chot_an_toan"] and not r["rac"]]
    print(f"{len(rows)} trang; {sum(1 for r in rows if r['rac'])} trang rác -> {out / 'garbage_pages.csv'}")
    print(f"chốt an toàn (Điều N / bảng Markdown hợp lệ) giữ lại {len(kept)} trang thỏa >= 2 điều kiện: " + ", ".join(f"{r['doc_id'][:16]} tr.{r['trang']} ({r['chot_an_toan_giu_lai']})" for r in kept))


if __name__ == "__main__":
    main()
