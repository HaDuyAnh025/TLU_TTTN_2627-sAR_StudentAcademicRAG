"""Đánh giá end-to-end tầng trả lời trên DEV (3 chế độ quyết định đa phiên bản). Mặc định dry-run; thêm --yes để gọi API.

    python scripts/eval_e2e.py          # kiểm cổng (DEV_FROZEN, FROZEN/index) + ước tính chi phí, KHÔNG gọi LLM
    python scripts/eval_e2e.py --yes    # chạy thật -> data/eval/runs/<ts>_e2e/{summary.md, per_question.jsonl, config.json}

Chỉ đọc data/eval/questions.jsonl. Chạy trên DEV; không chỉnh tham số trên TEST.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rag.config import load_config  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402
from rag.evaluation.retrieval_eval import ChunkIndex, check_index_gate, sha256_file  # noqa: E402
from rag.generation import e2e_eval as E  # noqa: E402
from rag.generation import guardrails as G  # noqa: E402
from rag.generation import prompts as P  # noqa: E402
from rag.generation.llm import OpenAILLM, llm_config  # noqa: E402
from rag.pipeline import Pipeline  # noqa: E402

MAX_COST_USD = 1.0
CHUNKS = ROOT / "data" / "processed" / "chunks"


def gates() -> tuple[list[dict], dict]:
    qpath = ROOT / "data" / "eval" / "questions.jsonl"
    rows = T.load_questions(qpath)
    dev = E.check_dev_frozen(rows, ROOT / "data" / "eval" / "DEV_FROZEN.md")
    ecfg = load_config("embedding")
    files = ["c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl", "c2_novlm_chunks.jsonl"]
    check_index_gate(CHUNKS / "FROZEN.md", ROOT / ecfg["usage_log"], CHUNKS, files=files)
    fz_sha = sha256_file(CHUNKS / "FROZEN.md")
    copy_d = ROOT / "docs" / "frozen" / "FROZEN_2026-11-29d.md"
    if not copy_d.exists() or sha256_file(copy_d) != fz_sha:
        raise SystemExit("Dừng: FROZEN.md hiện tại không phải bản docs/frozen/FROZEN_2026-11-29d.md")
    return rows, {"dev": dev, "frozen_md_sha": fz_sha, "questions_sha": sha256_file(qpath)}


def build_pipeline(base_cfg: dict, over: dict, retriever=None, llm=None) -> Pipeline:
    cfg = copy.deepcopy(base_cfg)
    cfg.update(over)
    pipe = Pipeline(cfg, retriever=retriever, llm=llm)
    last: dict = {}
    orig = pipe.plan

    def plan(*a, **k):
        pl = orig(*a, **k)
        last["pl"] = pl
        return pl

    pipe.plan, pipe._last = plan, last
    return pipe


def dry_run(qs: list[dict], base: dict, meta: dict) -> float:
    pipe = build_pipeline(base, E.MODES["v4_text"])
    print("[warm-up]", pipe.warmup())
    price = base["price_per_1m_tokens"]
    tin = tout_lo = tout_hi = calls = n_decide = 0
    for q in qs:
        r = pipe.estimate([q["question"]], q.get("user_ctx"))[0]
        tin += r["input_tokens"]
        calls += r["calls"]
        tout_lo += r.get("out_low", 0) if r["calls"] else 0
        tout_hi += r.get("out_high", 0) if r["calls"] else 0
        n_decide += 1 if r.get("versions") else 0
    ans = sum(1 for q in qs if E.expected_behavior(q) == "answer")
    one = tin / 1e6 * price["input"] + tout_hi / 1e6 * price["output"]
    v5_extra = n_decide * 1600 / 1e6 * price["input"] + n_decide * 120 / 1e6 * price["output"]
    judge = 3 * ans * (900 / 1e6 * E.JUDGE_PRICE["input"] + 700 / 1e6 * E.JUDGE_PRICE["output"])
    total = one * 3 + 2 * v5_extra + judge
    print(f"[DRY-RUN] dev {len(qs)} câu; mỗi chế độ ≈ {calls} lần gọi, {tin} token vào, ra tối đa ≈ {tout_hi}; câu nhiều phiên bản ≈ {n_decide}")
    print(f"  trả lời: ≈ {one:.4f} USD x 3 chế độ (+ v5 thêm ≈ {v5_extra:.4f} x 2); judge ≈ {judge:.4f} USD (tối đa {3 * ans} lần gọi, thực tế ít hơn do dùng chung câu trả lời giống nhau)")
    print(f"  TỔNG ƯỚC TÍNH (cận trên): {total:.4f} USD (trần dừng {MAX_COST_USD} USD)")
    return total


def run(qs: list[dict], base: dict, meta: dict, out_dir: Path) -> None:
    ix = ChunkIndex.load(CHUNKS / "c2_chunks.jsonl")
    llm = OpenAILLM(base)
    judge = E.Judge(llm._get_client, ROOT / "data" / "processed" / "llm_usage.jsonl")
    first = build_pipeline(base, E.MODES["v4_text"], llm=llm)
    print("[warm-up]", first.warmup())
    retr = first.retriever
    out_dir.mkdir(parents=True, exist_ok=True)
    per_q: dict[str, list[dict]] = {m: [] for m in E.MODES}
    cost_answer = 0.0
    fout = (out_dir / "per_question.jsonl").open("w", encoding="utf-8")
    for mode, over in E.MODES.items():
        pipe = build_pipeline(base, over, retriever=retr, llm=llm)
        for i, q in enumerate(qs, 1):
            pipe._last.clear()
            r = pipe.answer(q["question"], q.get("user_ctx"))
            exp, act = E.expected_behavior(q), E.actual_behavior(r.behavior)
            pl = pipe._last.get("pl")
            items = pl.res.context.get("items", []) if pl is not None else []
            rec = {"id": q["id"], "mode": mode, "question": q["question"], "user_ctx": q.get("user_ctx"), "expected": exp, "actual": act, "behavior": r.behavior,
                   "reason": r.reason, "answer": r.answer, "timings": r.timings, "usage": r.usage, "number_recall": None, "citation_hit": None,
                   "citation_coverage": None, "judge": None, "version_decision": r.checks.get("version_decision"),
                   "regenerations": r.checks.get("regenerations"), "retrieval": {k: (r.retrieval or {}).get(k) for k in ("max_dense_cosine", "max_bm25", "bac_source")}}
            if act == "answer":
                cov = r.checks.get("citation_coverage")
                rec["citation_coverage"] = cov.get("coverage") if isinstance(cov, dict) else cov
                if exp == "answer":
                    rec["number_recall"] = E.number_recall(q.get("answer_ref", ""), r.answer)
                    rec["citation_hit"] = E.citation_hit(r.answer, items, q.get("expected") or [], ix)
                    rec["judge"] = judge.score(q["question"], q.get("answer_ref", ""), r.answer)
            cost_answer += r.usage.get("cost_usd") or 0
            if cost_answer + judge.cost() > MAX_COST_USD:
                raise SystemExit(f"Dừng: chi phí vượt {MAX_COST_USD} USD ({cost_answer + judge.cost():.4f})")
            per_q[mode].append(rec)
            fout.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            fout.flush()
            print(f"  [{mode} {i:2d}/{len(qs)}] {q['id']} {exp}->{act}({r.reason or '-'})" + (f" judge={rec['judge']['diem']}" if rec["judge"] else ""))
    fout.close()
    S = {m: E.summarize_mode(per_q[m]) for m in per_q}
    pv = base["prompt_version"]
    meta.update({"run": out_dir.name, "retrieval": base["retrieval"], "refusal": base["refusal"], "model": base["model"], "prompt_version": pv,
                 "prompt_sha": P.prompt_sha256(pv), "fuzzy_threshold": base.get("quote_fuzzy_threshold", 90), "judge_sha": E.judge_sha256(),
                 "cost_answer": cost_answer, "cost_judge": judge.cost()})
    (out_dir / "summary.md").write_text(E.summary_md(meta, S, per_q), encoding="utf-8")
    (out_dir / "config.json").write_text(json.dumps({"meta": meta, "llm_cfg": {k: (str(v) if isinstance(v, Path) else v) for k, v in base.items()},
                                                     "summary": S, "judge_calls": judge.calls}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\nXong. {out_dir}\n  trả lời {cost_answer:.4f} USD + judge {judge.cost():.4f} USD")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="gọi API thật (mặc định chỉ dry-run)")
    a = ap.parse_args()
    rows, meta = gates()
    qs = E.dev_questions(rows)
    print(f"Cổng đạt: DEV_FROZEN khớp ({meta['dev']['n']} câu, sha {meta['dev']['sha256'][:12]}…); FROZEN.md khớp index + file chunk + docs/frozen/FROZEN_2026-11-29d.md")
    base = llm_config()
    if base["retrieval"] != {"config": "c2", "mode": "hybrid"}:
        raise SystemExit(f"Dừng: cấu hình retrieval {base['retrieval']} khác chốt c2 + hybrid")
    est = dry_run(qs, base, meta)
    if est > MAX_COST_USD:
        raise SystemExit(f"Dừng: ước tính {est:.4f} USD > {MAX_COST_USD} USD")
    if not a.yes:
        print("Chưa gọi LLM. Thêm --yes để chạy thật.")
        return
    run(qs, base, meta, ROOT / "data" / "eval" / "runs" / (time.strftime("%Y%m%d-%H%M%S") + "_e2e"))


if __name__ == "__main__":
    main()
