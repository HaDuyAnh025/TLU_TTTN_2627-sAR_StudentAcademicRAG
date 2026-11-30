"""Đánh giá end-to-end tầng trả lời trên DEV (3 chế độ quyết định đa phiên bản). Mặc định dry-run; thêm --yes để gọi API.

    python scripts/eval_e2e.py          # kiểm cổng (DEV_FROZEN, FROZEN/index) + ước tính chi phí, KHÔNG gọi LLM
    python scripts/eval_e2e.py --yes    # chạy thật -> data/eval/runs/<ts>_e2e/{summary.md, per_question.jsonl, config.json}
    python scripts/eval_e2e.py --rescore data/eval/runs/<ts>_e2e   # tính lại chỉ số theo questions.jsonl hiện tại -> summary_rescored.md (không gọi LLM trả lời)

Chỉ đọc data/eval/questions.jsonl. Chạy trên DEV; không chỉnh tham số trên TEST.
"""
from __future__ import annotations

import argparse
import copy
import re
import subprocess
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
    over = dict(over)
    if over.pop("_gate_dense", False):
        cfg["refusal"] = {**cfg["refusal"], "min_bm25": None}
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


def dry_run(qs: list[dict], base: dict, meta: dict, n_modes: int = 3) -> float:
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
    total = one * n_modes + (n_modes - 1) * v5_extra + judge * n_modes / 3
    print(f"[DRY-RUN] dev {len(qs)} câu; mỗi chế độ ≈ {calls} lần gọi, {tin} token vào, ra tối đa ≈ {tout_hi}; câu nhiều phiên bản ≈ {n_decide}")
    print(f"  trả lời: ≈ {one:.4f} USD x 3 chế độ (+ v5 thêm ≈ {v5_extra:.4f} x 2); judge ≈ {judge:.4f} USD (tối đa {3 * ans} lần gọi, thực tế ít hơn do dùng chung câu trả lời giống nhau)")
    print(f"  TỔNG ƯỚC TÍNH (cận trên): {total:.4f} USD (trần dừng {MAX_COST_USD} USD)")
    return total


def run(qs: list[dict], base: dict, meta: dict, out_dir: Path, modes: list[str] | None = None, group_map: dict | None = None) -> None:
    ix = ChunkIndex.load(CHUNKS / "c2_chunks.jsonl")
    llm = OpenAILLM(base)
    judge = E.Judge(llm._get_client, ROOT / "data" / "processed" / "llm_usage.jsonl")
    first = build_pipeline(base, E.MODES["v4_text"], llm=llm)
    print("[warm-up]", first.warmup())
    retr = first.retriever
    out_dir.mkdir(parents=True, exist_ok=True)
    per_q: dict[str, list[dict]] = {m: [] for m in (modes or E.DEFAULT_MODES)}
    cost_answer = 0.0
    fout = (out_dir / "per_question.jsonl").open("w", encoding="utf-8")
    for mode in (modes or E.DEFAULT_MODES):
        over = E.MODES[mode]
        pipe = build_pipeline(base, over, retriever=retr, llm=llm)
        for i, q in enumerate(qs, 1):
            pipe._last.clear()
            r = pipe.answer(q["question"], q.get("user_ctx"))
            exp, act = E.expected_behavior(q), E.actual_behavior(r.behavior)
            pl = pipe._last.get("pl")
            items = E.cited_items(pl)
            rec = {"id": q["id"], "mode": mode, "question": q["question"], "user_ctx": q.get("user_ctx"), "expected": exp, "actual": act, "behavior": r.behavior,
                   "reason": r.reason, "answer": r.answer, "timings": r.timings, "usage": r.usage, "number_recall": None, "citation_hit": None,
                   "citation_coverage": None, "judge": None, "version_decision": r.checks.get("version_decision"),
                   "regenerations": r.checks.get("regenerations"), "retrieval": {k: (r.retrieval or {}).get(k) for k in ("max_dense_cosine", "max_bm25", "bac_source")},
                   "gold": q.get("answer_ref", ""), "spans": E.span_key(q), "ctx": E.compact_ctx(items)}   # để --rescore biết đáp án/span lúc chạy và khỏi truy hồi lại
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
    if group_map is not None:
        meta["dev"] = meta["test"]   # tiêu đề summary hiển thị tập đang chấm
    meta["notes_md"] = ["## Quyết định chốt chế độ quyết định đa phiên bản", "",
                        "Chốt `v5_json_quote` + `quote_match: fuzzy` làm mặc định (llm.yaml). Lý do: e2e dev không phân biệt 3 chế độ (chỉ 3 câu đi qua bước quyết định, "
                        "khác biệt nằm trong nhiễu sinh); chọn theo đảm bảo tất định chống bịa ở bước quyết định.",
                        f"Cổng từ chối của run này: {base['refusal']}", ""]
    if group_map is not None:
        meta["notes_md"] = []
        (out_dir / "summary.md").write_text(E.test_summary_md(meta, per_q, group_map), encoding="utf-8")
    else:
        (out_dir / "summary.md").write_text(E.summary_md(meta, S, per_q), encoding="utf-8")
    (out_dir / "config.json").write_text(json.dumps({"meta": meta, "llm_cfg": {k: (str(v) if isinstance(v, Path) else v) for k, v in base.items()},
                                                     "summary": S, "judge_calls": judge.calls}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"\nXong. {out_dir}\n  trả lời {cost_answer:.4f} USD + judge {judge.cost():.4f} USD")


def rescore_run(run_dir: Path, use_judge: bool = True) -> Path:
    """Tính lại mọi chỉ số của một run đã lưu theo questions.jsonl hiện tại, KHÔNG gọi LLM trả lời; judge chỉ cho câu đổi đáp án vàng."""
    run_dir = Path(run_dir)
    recs = [json.loads(l) for l in (run_dir / "per_question.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    cfg = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    meta = cfg["meta"]
    qpath = ROOT / "data" / "eval" / "questions.jsonl"
    rows = T.load_questions(qpath)
    ecfg = load_config("embedding")
    check_index_gate(CHUNKS / "FROZEN.md", ROOT / ecfg["usage_log"], CHUNKS, files=["c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl", "c2_novlm_chunks.jsonl"])
    base_rows = E.find_baseline(qpath.parent, meta["questions_sha"])
    baseline = "tìm thấy bản khớp sha (so đúng với lúc chạy)" if base_rows is not None else "KHÔNG tìm thấy bản khớp sha"
    ix = ChunkIndex.load(CHUNKS / "c2_chunks.jsonl")
    base = llm_config()
    state: dict = {"pipe": None, "judge": None, "llm": None, "ctx": {}}

    def ctx_fn(rec: dict):
        if rec.get("ctx") is not None:
            return rec["ctx"], False
        if rec["id"] not in state["ctx"]:
            if state["pipe"] is None:
                state["pipe"] = build_pipeline(base, E.MODES["v4_text"])
            pl = state["pipe"].plan(rec["question"], rec.get("user_ctx"))   # chỉ truy hồi + cổng, không gọi LLM
            state["ctx"][rec["id"]] = E.cited_items(pl)
        return state["ctx"][rec["id"]], True

    def judge_fn(question: str, gold: str, answer: str) -> dict:
        if state["judge"] is None:
            state["llm"] = OpenAILLM(base)
            state["judge"] = E.Judge(state["llm"]._get_client, ROOT / "data" / "processed" / "llm_usage.jsonl")
        if state["judge"].cost() > MAX_COST_USD:
            raise RuntimeError(f"judge vượt {MAX_COST_USD} USD")
        return state["judge"].score(question, gold, answer)

    out, N = E.rescore(recs, rows, base_rows, ctx_fn, judge_fn, ix, use_judge=use_judge)
    jd = state["judge"]
    jcalls, jcost = (jd.calls, jd.cost()) if jd else (0, 0.0)
    modes = [m for m in E.MODES if any(r["mode"] == m for r in out)]
    per_q = {m: [r for r in out if r["mode"] == m] for m in modes}
    S = {m: E.summarize_mode(per_q[m]) for m in modes}
    fp = T.split_fingerprint(rows, "dev")
    m2 = {**meta, "run": run_dir.name + " (tính lại)", "dev": {"n": fp["n"], "sha256": fp["sha256"]}, "questions_sha": sha256_file(qpath),
          "cost_judge": meta.get("cost_judge", 0) + jcost}
    md = E.summary_md(m2, S, per_q).replace("(khớp DEV_FROZEN.md)", "(dev hiện tại, có thể khác DEV_FROZEN.md)").split(chr(10))
    md = md[:2] + E.rescore_notes_md(N, jcalls, jcost, run_dir.name, baseline) + md[2:]
    (run_dir / "summary_rescored.md").write_text(chr(10).join(md), encoding="utf-8")
    with (run_dir / "per_question_rescored.jsonl").open("w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    print(f"Đã ghi {run_dir / 'summary_rescored.md'}: giữ {len(out) // max(1, len(modes))} câu x {len(modes)} chế độ; bỏ {len(N['dropped'])}; "
          f"citation tính lại {len(N['citation_recomputed'])}; judge chấm lại {jcalls} lần ({jcost:.4f} USD)")
    return run_dir / "summary_rescored.md"


TEST_COST_CAP = 2.0
LOCK = ROOT / "data" / "eval" / "runs" / "TEST_RUN_LOCK.json"


def frozen_set_sha(path: Path, label: str) -> dict:
    txt = Path(path).read_text(encoding="utf-8")
    m = re.search(r"sha256[^`]*`([0-9a-f]{64})`", txt)
    n = re.search(r"Số câu " + label + r": \*\*(\d+)\*\*", txt)
    return {"sha256": m.group(1) if m else None, "n": int(n.group(1)) if n else None}


def test_gates() -> tuple[list[dict], dict]:
    """Kiểm trước khi chạy TEST: sha TESTSET_FROZEN, FROZEN (d) + index, kế hoạch đã commit, cấu hình khớp kế hoạch."""
    qpath = ROOT / "data" / "eval" / "questions.jsonl"
    rows = T.load_questions(qpath)
    cur = T.split_fingerprint(rows, "test")
    fz = frozen_set_sha(ROOT / "data" / "eval" / "TESTSET_FROZEN.md", "test")
    if fz["sha256"] != cur["sha256"] or fz["n"] != cur["n"]:
        raise SystemExit(f"Dừng: tập test lệch TESTSET_FROZEN.md (file {fz}; hiện tại {cur['sha256']} n={cur['n']})")
    copy_t = ROOT / "docs" / "frozen" / "TESTSET_FROZEN_2026-11-29.md"
    if not copy_t.exists() or cur["sha256"] not in copy_t.read_text(encoding="utf-8"):
        raise SystemExit("Dừng: docs/frozen/TESTSET_FROZEN_2026-11-29.md thiếu hoặc không chứa sha tập test")
    dev = E.check_dev_frozen(rows, ROOT / "data" / "eval" / "DEV_FROZEN.md")
    ecfg = load_config("embedding")
    check_index_gate(CHUNKS / "FROZEN.md", ROOT / ecfg["usage_log"], CHUNKS, files=["c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl", "c2_novlm_chunks.jsonl"])
    fz_sha = sha256_file(CHUNKS / "FROZEN.md")
    copy_d = ROOT / "docs" / "frozen" / "FROZEN_2026-11-29d.md"
    if not copy_d.exists() or sha256_file(copy_d) != fz_sha:
        raise SystemExit("Dừng: FROZEN.md hiện tại không phải bản docs/frozen/FROZEN_2026-11-29d.md")
    plan = "docs/eval_plan_final.md"
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", plan], cwd=ROOT, capture_output=True).returncode == 0
    clean = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", plan], cwd=ROOT).returncode == 0
    if not (tracked and clean):
        raise SystemExit(f"Dừng: {plan} chưa được commit (tracked={tracked}, không thay đổi so với HEAD={clean})")
    c, rcfg = llm_config(), load_config("retrieval")
    want = [("retrieval", c["retrieval"], {"config": "c2", "mode": "hybrid"}), ("min_dense_cosine", c["refusal"]["min_dense_cosine"], 0.4640),
            ("min_bm25", c["refusal"]["min_bm25"], 18.04), ("version_decision", c["version_decision"], "v5_json_quote"),
            ("quote_match", c["version_decision_quote_match"], "fuzzy"), ("quote_fuzzy_threshold", c["quote_fuzzy_threshold"], 90),
            ("prompt_version", c["prompt_version"], "v4"), ("multi_version", c["multi_version"], "llm_decide"),
            ("time_boost.enabled", (rcfg.get("time_boost") or {}).get("enabled"), False), ("judge_model", E.JUDGE_MODEL, "gpt-5.4-mini")]
    bad = [f"{k}: {got!r} != {exp!r}" for k, got, exp in want if got != exp]
    if bad:
        raise SystemExit("Dừng: cấu hình không khớp docs/eval_plan_final.md:" + chr(10) + "  " + (chr(10) + "  ").join(bad))
    plan_commit = subprocess.run(["git", "log", "-1", "--format=%h", "--", plan], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return rows, {"dev": dev, "test": {k: cur[k] for k in ("n", "sha256", "ids")}, "frozen_md_sha": fz_sha, "questions_sha": sha256_file(qpath), "plan_commit": plan_commit, "split": "test"}


def rebuild_test(run_dir: Path) -> None:
    """Dựng lại báo cáo từ per_question.jsonl đã lưu (KHÔNG gọi API): dùng khi bước ghi summary/config lỗi sau khi chạy xong."""
    recs = [json.loads(l) for l in (run_dir / "per_question.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    rows, meta = test_gates()
    qs = {r["id"]: r for r in rows}
    group_map = {i: E.group_of(qs[i]) for i in {r["id"] for r in recs}}
    base = llm_config()
    per_q: dict[str, list[dict]] = {}
    for r in recs:
        per_q.setdefault(r["mode"], []).append(r)
    S = {m: E.summarize_mode(per_q[m]) for m in per_q}
    cost_answer = sum((r["usage"].get("cost_usd") or 0) for r in recs)
    jr = [r["judge"] for r in recs if r.get("judge") and not r["judge"].get("cached")]
    cost_judge = sum(j.get("input_tokens", 0) for j in jr) / 1e6 * E.JUDGE_PRICE["input"] + sum(j.get("output_tokens", 0) for j in jr) / 1e6 * E.JUDGE_PRICE["output"]
    pv = base["prompt_version"]
    meta.update({"run": run_dir.name, "retrieval": base["retrieval"], "refusal": base["refusal"], "model": base["model"], "prompt_version": pv,
                 "prompt_sha": P.prompt_sha256(pv), "fuzzy_threshold": base.get("quote_fuzzy_threshold", 90), "judge_sha": E.judge_sha256(),
                 "cost_answer": cost_answer, "cost_judge": cost_judge, "notes_md": []})
    meta["dev"] = meta["test"]
    (run_dir / "summary.md").write_text(E.test_summary_md(meta, per_q, group_map), encoding="utf-8")
    (run_dir / "config.json").write_text(json.dumps({"meta": meta, "llm_cfg": {k: (str(v) if isinstance(v, Path) else v) for k, v in base.items()}, "summary": S,
                                                     "judge_calls": len(jr), "note": "dựng lại từ per_question.jsonl (bước ghi config.json lần chạy đầu lỗi do khóa tuple trong metadata; không gọi lại API)"},
                                                    ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Đã dựng lại {run_dir}: {len(recs)} bản ghi, {len(per_q)} chế độ; trả lời {cost_answer:.4f} USD + judge {cost_judge:.4f} USD")


def main_test(a) -> None:
    global MAX_COST_USD
    if not a.final:
        raise SystemExit("Tập test chỉ chạy cuối để báo cáo: thêm --final. KHÔNG chỉnh tham số dựa trên kết quả test.")
    rows, meta = test_gates()
    ids = set(meta["test"]["ids"])
    qs = sorted((r for r in rows if r["id"] in ids), key=lambda r: r["id"])
    group_map = {q["id"]: E.group_of(q) for q in qs}
    print(f"Cổng TEST đạt: TESTSET_FROZEN khớp ({meta['test']['n']} câu: {sum(g == 'llm' for g in group_map.values())} LLM-sinh, "
          f"{sum(g == 'human' for g in group_map.values())} human; sha {meta['test']['sha256'][:12]}…); FROZEN (d) khớp index; "
          f"docs/eval_plan_final.md đã commit ({meta['plan_commit']}); cấu hình khớp kế hoạch")
    MAX_COST_USD = TEST_COST_CAP
    base = llm_config()
    est = dry_run(qs, base, meta, n_modes=len(E.TEST_MODES))
    if est > TEST_COST_CAP:
        raise SystemExit(f"Dừng: ước tính {est:.4f} USD > {TEST_COST_CAP} USD")
    if not a.yes:
        print("Chưa gọi LLM. Thêm --yes để chạy thật.")
        return
    if LOCK.exists() and not a.infra_retry:
        raise SystemExit(f"Dừng: test đã chạy ({LOCK.read_text(encoding='utf-8')[:200]}). Chỉ chạy lại khi lỗi hạ tầng: --infra-retry LY_DO")
    log = json.loads(LOCK.read_text(encoding="utf-8")) if LOCK.exists() else {"runs": []}
    log["runs"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "reason": a.infra_retry or "chạy lần đầu", "test_sha": meta["test"]["sha256"]})
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    run(qs, base, meta, ROOT / "data" / "eval" / "runs" / (time.strftime("%Y%m%d-%H%M%S") + "_e2e_TEST"), list(E.TEST_MODES), group_map)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="gọi API thật (mặc định chỉ dry-run)")
    ap.add_argument("--rescore", metavar="RUN_DIR", help="tính lại chỉ số của run đã lưu theo questions.jsonl hiện tại (không gọi LLM trả lời)")
    ap.add_argument("--modes", help="chỉ chạy các chế độ này, vd v5_fuzzy (mặc định cả 3)")
    ap.add_argument("--gate", choices=["or", "dense"], help="or = dense<min_dense_cosine HOẶC bm25<min_bm25; dense = chỉ dense (min_bm25=null). Mặc định theo llm.yaml")
    ap.add_argument("--tag", default="e2e", help="hậu tố tên thư mục run")
    ap.add_argument("--no-judge", action="store_true", help="với --rescore: không chấm lại judge (giữ điểm cũ)")
    ap.add_argument("--rebuild", metavar="RUN_DIR", help="dựng lại summary.md/config.json của run TEST từ per_question.jsonl (không gọi API)")
    ap.add_argument("--split", default="dev", choices=["dev", "test"])
    ap.add_argument("--final", action="store_true", help="bắt buộc khi --split test: chạy MỘT LẦN cuối, chỉ để báo cáo")
    ap.add_argument("--infra-retry", metavar="LY_DO", help="chạy lại test sau lỗi hạ tầng (ghi lý do vào khóa); không dùng để chạy lại vì kết quả")
    a = ap.parse_args()
    if a.rebuild:
        return rebuild_test(Path(a.rebuild))
    if a.split == "test":
        return main_test(a)
    if a.rescore:
        rescore_run(Path(a.rescore), use_judge=not a.no_judge)
        return
    rows, meta = gates()
    qs = E.dev_questions(rows)
    print(f"Cổng đạt: DEV_FROZEN khớp ({meta['dev']['n']} câu, sha {meta['dev']['sha256'][:12]}…); FROZEN.md khớp index + file chunk + docs/frozen/FROZEN_2026-11-29d.md")
    base = llm_config()
    if a.gate == "dense":
        base["refusal"] = {**base["refusal"], "min_bm25": None}
    modes = a.modes.split(",") if a.modes else None
    if modes and not set(modes) <= set(E.MODES):
        raise SystemExit(f"--modes phải thuộc {list(E.MODES)}")
    if base["retrieval"] != {"config": "c2", "mode": "hybrid"}:
        raise SystemExit(f"Dừng: cấu hình retrieval {base['retrieval']} khác chốt c2 + hybrid")
    est = dry_run(qs, base, meta)
    if est > MAX_COST_USD:
        raise SystemExit(f"Dừng: ước tính {est:.4f} USD > {MAX_COST_USD} USD")
    if not a.yes:
        print("Chưa gọi LLM. Thêm --yes để chạy thật.")
        return
    run(qs, base, meta, ROOT / "data" / "eval" / "runs" / (time.strftime("%Y%m%d-%H%M%S") + "_" + a.tag), modes)


if __name__ == "__main__":
    main()
