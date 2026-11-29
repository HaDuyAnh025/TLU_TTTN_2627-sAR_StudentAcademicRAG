"""Cổng kiểm PII sau khi chunk (chạy TRƯỚC khi ghi FROZEN): quét các file chunk in_scope; còn vi phạm thì thoát mã 1 (không cho FROZEN).

Vi phạm:
  bang_ho_ten_ma_sv   chunk có dòng tiêu đề bảng chứa "Họ và tên" + ("Mã sinh viên" | MSV | "Cách thức liên hệ")
  sdt_ca_nhan_kem_ma_sv   chunk có SĐT cá nhân (phân loại của pii_scan) VÀ mã sinh viên A[0-9]{5}
  email_ca_nhan       chunk còn email không thuộc @thanglong.edu.vn (lẽ ra đã che bằng '*')

  python scripts/pii_gate.py [thư_mục_chunks]      # mặc định data/processed/chunks
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

from pii_scan import EMAIL, MASV, scan_doc  # noqa: E402
from rag.chunking.pii import KEEP_DOMAIN, is_pii_header  # noqa: E402

FILES = ["c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl", "c2_novlm_chunks.jsonl"]


def check_text(text: str) -> list[str]:
    out = []
    if any(l.count("|") >= 2 and is_pii_header(l) for l in text.split("\n")):
        out.append("bang_ho_ten_ma_sv")
    if MASV.search(text) and scan_doc(text).get("sdt_ca_nhan"):
        out.append("sdt_ca_nhan_kem_ma_sv")
    if any(not m.group(0).lower().endswith("@" + KEEP_DOMAIN) for m in EMAIL.finditer(text)):
        out.append("email_ca_nhan")
    return out


def run(d: Path) -> dict[str, dict[str, list[str]]]:
    bad: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for name in FILES:
        f = d / name
        if not f.exists():
            continue
        for line in f.open(encoding="utf-8"):
            r = json.loads(line)
            if not r["metadata"].get("in_scope", True):
                continue
            for kind in check_text(r["embed_text"] + "\n" + r["content"]):
                bad[name][kind].append(f"{r['metadata']['doc_id']}::{r['chunk_id']}")
    return bad


def main() -> int:
    d = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE.parent / "data" / "processed" / "chunks"
    bad = run(d)
    if not bad:
        print(f"CỔNG PII: ĐẠT ({d})")
        return 0
    print(f"CỔNG PII: KHÔNG ĐẠT ({d}) — KHÔNG ghi FROZEN")
    for name, kinds in bad.items():
        for kind, ids in kinds.items():
            docs = Counter(i.split("::", 1)[0][:22] for i in ids)
            print(f"  {name} | {kind}: {len(ids)} chunk | theo tài liệu {dict(docs)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
