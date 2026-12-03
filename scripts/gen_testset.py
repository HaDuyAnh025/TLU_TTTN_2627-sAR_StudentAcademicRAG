"""Sinh bộ câu hỏi đánh giá retrieval từ VĂN BẢN TÀI LIỆU (không từ chunk) và quản lý data/eval/questions.jsonl.

  python scripts/gen_testset.py                  # dry-run: số lần gọi, token ước tính, chi phí (KHÔNG gọi API)
  python scripts/gen_testset.py --yes            # gọi LLM (chạy tiếp được nếu hết quota), rồi hậu xử lý -> questions.jsonl (pending)
  python scripts/gen_testset.py --build          # chỉ hậu xử lý lại từ log thô (không gọi mạng)
  python scripts/gen_testset.py --split          # (SAU KHI duyệt xong) chia dev/test phân tầng theo seed; câu đã có split được giữ
  python scripts/gen_testset.py --merge a.jsonl b.jsonl   # gộp kết quả của nhiều người duyệt
  python scripts/gen_testset.py --stats          # số câu theo trạng thái / doc_type / type
  python scripts/gen_testset.py --check --set test2   # kiểm bộ riêng test2
  python scripts/gen_testset.py --split-test2    # chia test2 thành dev2/test2 (một lần)
  python scripts/gen_testset.py --freeze-test2   # ghi data/eval/TEST2_FROZEN.md + docs/frozen/

Chỉ ĐỌC data/processed/docs/ và configs/; chỉ GHI data/eval/ (questions.jsonl, testset_gen/).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.config import ROOT  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402
from rag.evaluation import testset_gen as G  # noqa: E402

FROZEN_MARK = re.compile(r"Nguồn:\s*clean sau khi gộp label")


def frozen_ok() -> tuple[bool, str]:
    p = ROOT / "data" / "processed" / "chunks" / "FROZEN.md"
    if not p.exists():
        return False, "không có data/processed/chunks/FROZEN.md"
    txt = p.read_text(encoding="utf-8")
    return bool(FROZEN_MARK.search(txt)), T.sha256_text(txt)[:16]


def print_stats(rows: list[dict]) -> None:
    print(f"Tổng {len(rows)} câu. Theo trạng thái: {dict(Counter(r['review']['status'] for r in rows))}")
    print("Theo split:", dict(Counter(r.get("split") or "-" for r in rows)))
    print("doc_type × type:")
    for (d, t), v in sorted(Counter((r["doc_type"], r["type"]) for r in rows).items()):
        print(f"  {d:16s} {t:14s} {v}")


def extra_vlm(a, cfg, docs, model: str, qpath: Path, gdir: Path) -> None:
    import math
    existing = T.load_questions(qpath)
    calls = G.extra_vlm_calls(cfg, docs, G.used_unit_ranges(existing), math.ceil(a.extra_vlm * (1 + cfg["overgen"])))
    raw_path = gdir / "raw_calls_extra_vlm.jsonl"
    done = {r["call_id"] for r in G.read_raw(raw_path)}
    info = G.dry_run(calls, cfg, model, done)
    print(f"Bổ sung ctdt-VLM tra_bang: {info['n_calls']} lời gọi mới, vào ~{info['input_tokens']:,} / ra ~{info['output_tokens']:,} token, ~{info['cost_usd']:.3f} USD")
    ok, why = frozen_ok()
    if not ok and not a.skip_frozen_check:
        raise SystemExit(f"CHƯA gọi API: FROZEN.md chưa có dòng 'Nguồn: clean sau khi gộp label…' ({why}).")
    if not a.yes:
        return print("Chưa gọi API. Xác nhận bằng --yes")
    mc = cfg["generation"].get("max_cost_usd")
    if mc is not None and info["cost_usd"] > mc:
        raise SystemExit(f"CHƯA gọi API: chi phí {info['cost_usd']:.3f} > max_cost_usd={mc}")
    chat = G.OpenAIChat(model, cfg["generation"]["temperature"], cfg["generation"]["max_completion_tokens"])
    res = G.run_calls(calls, chat, raw_path, model, cfg)
    ok_q, rejected = G.build_questions(calls, G.read_raw(raw_path), cfg, docs, existing)
    ok_q = ok_q[: a.extra_vlm]   # sinh dư rồi cắt về N; phần dư vẫn nằm trong log thô
    T.save_questions(existing + ok_q, qpath)
    print(f"Thêm được {len(ok_q)}/{a.extra_vlm} câu (dừng: {res['stopped']}); loại tự động: {dict(Counter(r['reason'] for r in rejected))}")
    for q in ok_q:
        print(f"- [{q['id']}] {q['question']}  (trùng từ {q['lexical_overlap']})")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--yes", action="store_true", help="gọi LLM thật")
    ap.add_argument("--build", action="store_true", help="chỉ hậu xử lý từ log thô")
    ap.add_argument("--split", action="store_true")
    ap.add_argument("--merge", nargs="+", metavar="FILE")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--freeze-dev", action="store_true", help="ghi data/eval/DEV_FROZEN.md (sha256 tập dev + số câu theo behavior x doc_type)")
    ap.add_argument("--freeze-test", action="store_true", help="ghi data/eval/TESTSET_FROZEN.md (sha256 tập test + số câu theo nhóm LLM/human x behavior x doc_type); CHỈ ghi, không chạy test")
    ap.add_argument("--check", action="store_true", help="thống kê theo trạng thái/behavior/doc_type + kiểm tự động các câu còn dùng (chỉ đọc)")
    ap.add_argument("--set", dest="qset", default="main", choices=["main", "test2"], help="với --check: bộ câu cần kiểm")
    ap.add_argument("--split-test2", action="store_true", help="chia bộ test2 thành dev2/test2 theo configs/testset.yaml: test2_split")
    ap.add_argument("--freeze-test2", action="store_true", help="ghi data/eval/TEST2_FROZEN.md và docs/frozen/TEST2_FROZEN_<ngày>.md; không chạy hệ thống")
    ap.add_argument("--checklist", action="store_true", help="xuất data/eval/review_checklist.xlsx + .md (không đổi review.status)")
    ap.add_argument("--skip-frozen-check", action="store_true", help="bỏ kiểm FROZEN.md mới (chỉ để thử)")
    ap.add_argument("--price-in", type=float, help="USD / 1 triệu token đầu vào (ghi đè configs/testset.yaml)")
    ap.add_argument("--price-out", type=float, help="USD / 1 triệu token đầu ra")
    ap.add_argument("--model", help="ghi đè mô hình (mặc định theo configs/ocr.yaml: vlm.openai.model)")
    ap.add_argument("--extra-vlm", type=int, metavar="N", help="sinh thêm N câu tra_bang cho nhóm ctdt-VLM (đơn vị mới, khác các đơn vị đã dùng), ghép vào questions.jsonl")
    ap.add_argument("--limit", type=int, help="chỉ gọi N lời gọi đầu (thử nhỏ)")
    a = ap.parse_args()

    cfg = T.testset_config()
    qpath, gdir = cfg["paths"]["questions"], cfg["paths"]["gen_dir"]
    gdir.mkdir(parents=True, exist_ok=True)

    if a.split_test2 or a.freeze_test2:
        from rag.evaluation import test2_set as S
        if a.split_test2:
            print(S.split(cfg))
        if a.freeze_test2:
            print(S.freeze(cfg))
        return
    if a.checklist:
        from rag.evaluation import review_checklist as RC
        r = RC.export(qpath, qpath.parent)
        print(f"Đã ghi {qpath.parent / 'review_checklist.xlsx'} (+ .md): {len(r['rows'])} câu; theo buổi: {dict(sorted(r['by_buoi'].items()))}")
        return
    if a.freeze_dev:
        rows = T.load_questions(qpath)
        fp = T.split_fingerprint(rows, "dev")
        fz = Path(qpath).parent / "FROZEN.md"
        lines = ["# DEV_FROZEN — tập câu dev đã chốt", "", f"Ghi lúc {T.now()}. Tập dev dùng để chỉnh tham số retrieval; KHÔNG sửa sau thời điểm này (sửa thì ghi lại file này và báo).", "",
                 f"- Số câu dev: **{fp['n']}**", f"- sha256 (theo id + câu hỏi + user_ctx + expected_behavior + type + doc_type + answer_ref + expected_match + span doc_id/char_start/char_end, sắp theo id): `{fp['sha256']}`",
                 f"- Quy tắc chia: configs/testset.yaml mục `split` (seed {cfg['seed']}); câu human vào test, ghi TESTSET_FROZEN sau khi có câu human.", "",
                 "| expected_behavior | doc_type | số câu |", "|---|---|---|"]
        lines += [f"| {b} | {d} | {n} |" for (b, d), n in sorted(fp["counts"].items())]
        lines += ["", "Id các câu dev: " + ", ".join(fp["ids"]), ""]
        out = Path(qpath).parent / "DEV_FROZEN.md"
        out.write_text(chr(10).join(lines), encoding="utf-8")
        print(f"Đã ghi {out}: {fp['n']} câu, sha256 {fp['sha256']}")
        return
    if a.freeze_test:
        rows = T.load_questions(qpath)
        fp = T.split_fingerprint(rows, "test")
        by_id = {r["id"]: r for r in rows}
        grp = lambda r: "human" if (r.get("created_by") == "human" or r.get("source") == "human") else "llm"  # noqa: E731
        cnt: dict[tuple, int] = {}
        for i in fp["ids"]:
            r = by_id[i]
            k = (grp(r), r["expected_behavior"], r["doc_type"])
            cnt[k] = cnt.get(k, 0) + 1
        tot: dict[str, int] = {}
        for (g, _, _), n in cnt.items():
            tot[g] = tot.get(g, 0) + n
        lines = ["# TESTSET_FROZEN — tập câu test đã chốt (CHƯA chạy)", "",
                 f"Ghi lúc {T.now()}. Tập test chỉ dùng để báo cáo (xem docs/eval_plan_final.md); không chọn hay chỉnh tham số theo kết quả test.", "",
                 f"- Số câu test: **{fp['n']}** (LLM-sinh {tot.get('llm', 0)}, human {tot.get('human', 0)})",
                 f"- sha256 (cùng cách tính với DEV_FROZEN.md, sắp theo id): `{fp['sha256']}`",
                 f"- Quy tắc chia: configs/testset.yaml mục `split` (seed {cfg['seed']}); câu human toàn bộ vào test.", "",
                 "| nhóm | expected_behavior | doc_type | số câu |", "|---|---|---|---|"]
        lines += [f"| {g} | {b} | {d} | {n} |" for (g, b, d), n in sorted(cnt.items())]
        lines += ["", "Id các câu test: " + ", ".join(fp["ids"]), ""]
        out = Path(qpath).parent / "TESTSET_FROZEN.md"
        out.write_text(chr(10).join(lines), encoding="utf-8")
        print(f"Đã ghi {out}: {fp['n']} câu, sha256 {fp['sha256']}")
        return
    if a.check:
        import json as _json
        from rag.evaluation import testset_checks as TC
        rows = T.load_questions(cfg["paths"]["test2"] if a.qset == "test2" else qpath)
        print(_json.dumps({"thong_ke": TC.stats(rows), "kiem_tra": TC.run_checks(rows, G.load_doc_meta())}, ensure_ascii=False, indent=1))
        return
    if a.stats:
        return print_stats(T.load_questions(qpath))
    if a.split:
        rows = T.load_questions(qpath)
        added = T.assign_splits(rows, cfg["seed"], cfg["dev_frac"], split_cfg=cfg.get("split"))
        T.save_questions(rows, qpath)
        print(f"Đã gán split: {added}. Tập test CHỈ chạy cuối để báo cáo; KHÔNG chỉnh tham số trên test.")
        return print_stats(rows)
    if a.merge:
        merged, st = T.merge_reviews(T.load_questions(qpath), [T.load_questions(Path(p)) for p in a.merge])
        T.save_questions(merged, qpath)
        print(f"Đã gộp: {st}")
        return print_stats(merged)

    if a.price_in is not None:
        cfg["generation"]["price_per_1m_tokens"]["input"] = a.price_in
    if a.price_out is not None:
        cfg["generation"]["price_per_1m_tokens"]["output"] = a.price_out
    model = a.model or G.gen_model(cfg)
    meta = G.load_doc_meta()
    docs = G.eligible_docs(meta)
    if a.extra_vlm:
        return extra_vlm(a, cfg, docs, model, qpath, gdir)
    print(f"{len(docs)} tài liệu đủ điều kiện (in_scope, hiệu lực, đại học). Lập kế hoạch lời gọi (chọn đơn vị từ văn bản, seed={cfg['seed']}); mất ~1 phút...")
    calls = G.plan_calls(cfg, docs, meta)
    raw_path = gdir / "raw_calls.jsonl"
    raw = G.read_raw(raw_path)
    done = {r["call_id"] for r in raw}
    slim = []
    for c in calls:
        s = {k: v for k, v in c.items() if k not in ("prompt", "unit", "versions", "cand")}
        if "unit" in c:
            s["unit_id"] = c["unit"]["unit_id"]
        slim.append(s)
    (gdir / "plan.json").write_text(json.dumps(slim, ensure_ascii=False, indent=1), encoding="utf-8")

    if not a.build:
        info = G.dry_run(calls, cfg, model, done)
        print("\n== DRY-RUN ==")
        print(f"mô hình: {info['model']}  (temperature=0)")
        print(f"số lời gọi cần chạy: {info['n_calls']} (đã có sẵn trong log: {info['n_done']}); theo loại: {info['by_kind']}")
        print(f"token ước tính: vào ~{info['input_tokens']:,}; ra ~{info['output_tokens']:,}")
        print("chi phí ước tính: " + (f"~{info['cost_usd']:.3f} USD" if info["cost_usd"] is not None else
                                      "CHƯA tính (điền price_per_1m_tokens trong configs/testset.yaml hoặc --price-in/--price-out)"))
        if not a.yes:
            print("\nChưa gọi API. Xác nhận bằng: python scripts/gen_testset.py --yes")
            return
        mc = cfg["generation"].get("max_cost_usd")
        if mc is not None and info["cost_usd"] is not None and info["cost_usd"] > mc:
            raise SystemExit(f"CHƯA gọi API: chi phí dry-run {info['cost_usd']:.3f} USD > max_cost_usd={mc}.")
        ok, why = frozen_ok()
        if not ok and not a.skip_frozen_check:
            raise SystemExit(f"CHƯA gọi API: FROZEN.md mới chưa có dòng 'Nguồn: clean sau khi gộp label…' ({why}). Chờ bộ chunk mới rồi chạy lại "
                             f"(hoặc --skip-frozen-check nếu chắc chắn).")
        chat = G.OpenAIChat(model, cfg["generation"]["temperature"], cfg["generation"]["max_completion_tokens"])
        todo = [c for c in calls if c["call_id"] not in done]
        if a.limit:
            todo = todo[: a.limit]
        res = G.run_calls(todo, chat, raw_path, model, cfg)
        if not chat.temperature_applied:
            print("Lưu ý: mô hình không nhận temperature=0; đã gọi với temperature mặc định (log ghi temperature=null).")
        if res["stopped"]:
            print(f"ĐÃ DỪNG ({res['stopped']}). Chạy tiếp: python scripts/gen_testset.py --yes")
        raw = G.read_raw(raw_path)

    existing = T.load_questions(qpath)
    ok_q, rejected = G.build_questions(calls, raw, cfg, docs, existing)
    T.save_questions(existing + ok_q, qpath)
    rej_path = gdir / "rejected.jsonl"
    rej_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rejected), encoding="utf-8")
    print("\n== KẾT QUẢ ==")
    print(G.summarize(ok_q, rejected))
    print("\n10 câu mẫu:")
    step = max(1, len(ok_q) // 10)
    for q in ok_q[::step][:10]:
        print(f"- [{q['doc_type']}/{q['type']}] {q['question']}  (trùng từ {q['lexical_overlap']})")
    print(f"\nĐã ghi {len(ok_q)} câu pending vào {qpath}; câu bị loại: {rej_path}")


if __name__ == "__main__":
    main()
