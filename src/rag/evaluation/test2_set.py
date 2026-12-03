"""Chia và đóng băng bộ câu riêng test2 (dev2 / test2). Chỉ đọc/ghi data/eval/ và docs/frozen/; không chạy hệ thống.

Dùng qua: python scripts/gen_testset.py --split-test2 | --freeze-test2
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from rag.config import ROOT
from rag.evaluation import testset as T
from rag.evaluation import testset_checks as TC

NHOM = ("khong_dau", "viet_tat", "ngan", "tiep_noi", "ngoai_pham_vi")
BEHAVIOR_SHORT = {"answer": "answer", "refuse": "refuse", "ask_clarify_or_multi_version": "ask_clarify"}


def frozen_path(cfg: dict) -> Path:
    return Path(cfg["paths"]["test2"]).parent / "TEST2_FROZEN.md"


def fingerprint(rows: list[dict], split: str) -> dict:
    return T.split_fingerprint(rows, split, T.TEST2_FP_EXTRA)


def blockers(rows: list[dict]) -> list[str]:
    """Id còn pending hoặc còn đề xuất chưa áp dụng: còn thì không được chia/đóng băng."""
    return sorted(r["id"] for r in rows
                  if r["review"]["status"] == "pending" or (r.get("suggestion") and not r["suggestion"].get("applied_by")))


def split(cfg: dict, doc_meta: dict | None = None) -> str:
    path = Path(cfg["paths"]["test2"])
    rows = T.load_questions(path)
    if bad := blockers(rows):
        raise SystemExit(f"Dừng: còn câu pending hoặc đề xuất chưa áp dụng: {', '.join(bad)}")
    if doc_meta is None:
        from rag.evaluation.testset_gen import load_doc_meta
        doc_meta = load_doc_meta()
    rep = TC.run_checks(rows, doc_meta)
    # so_dap_an / chi_dan / doc_loai chỉ cảnh báo; 3 kiểm dưới là lỗi cấu trúc
    errors = {k: [x["id"] for x in rep[k]] for k in ("quote", "refuse_span", "clarify_1doc") if rep[k]}
    if errors:
        raise SystemExit(f"Dừng: --check test2 lỗi: {errors}")
    n = T.assign_test2_split(rows, cfg["test2_split"])
    T.save_questions(rows, path)
    T.append_log(cfg["paths"]["test2_log"], {"time": T.now(), "action": "split_test2", "rule": cfg["test2_split"], "n": n})
    return f"Đã chia: {n}"


def counts_table(rows: list[dict]) -> list[str]:
    """Bảng nhom x expected_behavior x source_tag -> số câu ở dev2 và test2."""
    live = [r for r in rows if r["review"]["status"] in T.SCORED and r.get("split") in T.TEST2_SPLITS]
    c = Counter((r["nhom"], BEHAVIOR_SHORT[r["expected_behavior"]], r["source_tag"], r["split"]) for r in live)
    keys = sorted({k[:3] for k in c}, key=lambda k: (NHOM.index(k[0]) if k[0] in NHOM else len(NHOM), k))
    L = ["| nhom | expected_behavior | source_tag | dev2 | test2 | tổng |", "|---|---|---|---|---|---|"]
    for k in keys:
        d, t = c[k + ("dev2",)], c[k + ("test2",)]
        L.append(f"| {k[0]} | {k[1]} | {k[2]} | {d} | {t} | {d + t} |")
    d, t = (sum(v for k, v in c.items() if k[3] == s) for s in T.TEST2_SPLITS)
    L.append(f"| **tổng** | | | **{d}** | **{t}** | **{d + t}** |")
    return L


def freeze(cfg: dict, docs_frozen: Path | None = None) -> str:
    rows = T.load_questions(cfg["paths"]["test2"])
    if bad := blockers(rows):
        raise SystemExit(f"Dừng: còn câu pending hoặc đề xuất chưa áp dụng: {', '.join(bad)}")
    fps = {s: fingerprint(rows, s) for s in T.TEST2_SPLITS}
    if not all(fp["n"] for fp in fps.values()):
        raise SystemExit("Dừng: chưa chia test2 (chạy --split-test2 trước)")
    out = frozen_path(cfg)
    if out.exists():
        old = parse_frozen(out)
        if old != {s: {"n": fps[s]["n"], "sha256": fps[s]["sha256"]} for s in fps}:
            raise SystemExit(f"Dừng: {out} đã tồn tại với sha khác (tập đã đóng băng bị sửa?). Xem lại, đừng ghi đè.")
        return f"{out} đã có và khớp; không ghi lại"
    now = T.now()
    excluded = sorted(r["id"] for r in rows if r["review"]["status"] not in T.SCORED)
    L = ["# TEST2_FROZEN — bộ câu riêng test2 đã chia và chốt (CHƯA chạy hệ thống)", "",
         f"Ghi lúc {now}. dev2 dùng để chỉnh; test2 chỉ để báo cáo, không chọn hay chỉnh tham số theo kết quả test2. "
         "Không thuộc DEV_FROZEN / TESTSET_FROZEN.", "",
         f"- Số câu dev2: **{fps['dev2']['n']}**; sha256 dev2: `{fps['dev2']['sha256']}`",
         f"- Số câu test2: **{fps['test2']['n']}**; sha256 test2: `{fps['test2']['sha256']}`",
         "- sha256 tính trên: id + câu hỏi + user_ctx + expected_behavior + type + doc_type + answer_ref + expected_match + span "
         "doc_id/char_start/char_end + " + " + ".join(T.TEST2_FP_EXTRA) + ", sắp theo id",
         f"- Quy tắc chia: configs/testset.yaml mục `test2_split` {cfg['test2_split']}",
         f"- Câu Loại / Không chắc (không tính): {', '.join(excluded) or 'không có'}", ""]
    L += counts_table(rows)
    for s in T.TEST2_SPLITS:
        L += ["", f"Id {s}: " + ", ".join(fps[s]["ids"])]
    text = "\n".join(L) + "\n"
    out.write_text(text, encoding="utf-8")
    copy = Path(docs_frozen or ROOT / "docs" / "frozen") / f"TEST2_FROZEN_{now[:10]}.md"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(text, encoding="utf-8")
    return text + f"\nĐã ghi {out} và {copy}"


def parse_frozen(path: Path) -> dict:
    txt = Path(path).read_text(encoding="utf-8")
    out = {}
    for s in T.TEST2_SPLITS:
        n = re.search(rf"Số câu {s}: \*\*(\d+)\*\*", txt)
        h = re.search(rf"sha256 {s}: `([0-9a-f]{{64}})`", txt)
        out[s] = {"n": int(n.group(1)) if n else None, "sha256": h.group(1) if h else None}
    return out
