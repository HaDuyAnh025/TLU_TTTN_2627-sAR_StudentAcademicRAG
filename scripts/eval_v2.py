"""Chọn và báo cáo v2 theo docs/eval_plan_v2.md. Mặc định chỉ kiểm cổng + ước tính chi phí (dry-run).

  python scripts/eval_v2.py dev [--yes]                          # mục 2: lưới {b0,b1,b2} x {g0,g1,g2} + mốc v1 trên dev ∪ dev2
  python scripts/eval_v2.py test2 --selection RUN_DIR --yes      # mục 3: v1 và v2 trên test2, MỘT LẦN (TEST2_RUN_LOCK)
  python scripts/eval_v2.py posthoc --selection RUN_DIR --yes    # v2 trên test cũ 120 câu, ghi rõ post-hoc
"""
from __future__ import annotations

import argparse
import inspect
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import eval_e2e  # noqa: E402
import eval_test2  # noqa: E402
from rag.embedding.settings import embedding_config  # noqa: E402
from rag.evaluation import test2_eval as V  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402
from rag.evaluation.retrieval_eval import ChunkIndex  # noqa: E402
from rag.generation import e2e_eval as E  # noqa: E402
from rag.generation import v2_eval as V2  # noqa: E402
from rag.generation.llm import OpenAILLM, cost_usd, llm_config  # noqa: E402

MAX_COST_USD = 2.0
RUNS = ROOT / "data" / "eval" / "runs"
CHUNKS = ROOT / "data" / "processed" / "chunks"
PLAN = "docs/eval_plan_v2.md"
LEDGER = RUNS / "V2_COST.json"   # trần 2 USD dùng CHUNG cho chọn + test2 + post-hoc
f3 = E.f3


def plan_committed() -> None:
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", PLAN], cwd=ROOT, capture_output=True).returncode == 0
    if not tracked or subprocess.run(["git", "diff", "--quiet", "HEAD", "--", PLAN], cwd=ROOT).returncode != 0:
        raise SystemExit(f"Dừng: {PLAN} chưa được commit hoặc đang sửa dở")


def ledger() -> dict:
    return json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else {}


def spent_before() -> float:
    return float(sum(ledger().values()))


def config_lines(systems: dict) -> list[str]:
    return ["", "## Cấu hình v2 đã truyền cho từng hệ thống", ""] + [f"- **{n}**: `{json.dumps(c, ensure_ascii=False)}`" for n, c in systems.items()]


def git_head() -> str:
    return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def dev_sets() -> tuple[list[dict], list[dict], dict]:
    rows, meta = eval_e2e.gates()                 # DEV_FROZEN + index khớp FROZEN d
    dev2, meta2 = eval_test2.gates("dev2")        # TEST2_FROZEN + index
    return E.dev_questions(rows), dev2, {"dev": meta["dev"], "dev2": {"n": meta2["n"], "sha256": meta2["sha256"]}, "frozen_md_sha": meta2["frozen_md_sha"]}


class Bench:
    """Retriever thật (embedding trên cache TẠM để latency công bằng giữa các ô), LLM dùng lại lời gọi giống hệt, judge."""

    def __init__(self, run_name: str) -> None:
        from rag.retrieval.dense import QueryEmbedder
        from rag.retrieval.retriever import Retriever
        self.base = {**llm_config(), "metrics_log": None}
        self.run_name = run_name
        self.clock, self.max_cost = V2.Clock(), MAX_COST_USD - sum(v for k, v in ledger().items() if k != run_name)
        self.llm = V2.MemoLLM(OpenAILLM(self.base), self.clock)
        self.judge = E.Judge(self.llm._get_client, ROOT / "data" / "processed" / "llm_usage.jsonl")
        ecfg = embedding_config()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        real = Retriever()
        real._embedder = V2.MemoEmbedder(QueryEmbedder({**ecfg, "cache_dir": Path(self.tmp.name)}), self.clock)
        self.recorder = V.RecordingRetriever(real)
        self.ix = ChunkIndex.load(CHUNKS / "c2_chunks.jsonl")
        print("[warm-up]", self.pipeline(V2.V1_CONFIG)[0].warmup())

    def pipeline(self, v2: dict, extra: dict | None = None):
        return V.build_pipeline(self.base, {**E.MODES["v5_fuzzy"], "v2": v2, **(extra or {})}, self.recorder, self.llm)

    def spent(self) -> float:
        return sum(cost_usd(self.base, r.input_tokens, r.output_tokens) or 0 for r in self.llm.spent) + self.judge.cost()

    def guard(self) -> None:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        LEDGER.write_text(json.dumps({**ledger(), self.run_name: round(self.spent(), 6)}, ensure_ascii=False, indent=1), encoding="utf-8")
        if self.spent() > self.max_cost:
            raise SystemExit(f"Dừng: chi phí vượt phần còn lại của trần {MAX_COST_USD} USD (run này {self.spent():.4f}, còn được {self.max_cost:.4f})")

    def signals(self, norm: str, qs: list[dict]) -> list[dict]:
        pipe, last = self.pipeline(V2.v2_config(norm, "g0"), {"refusal": {"min_dense_cosine": V2.BLOCK_ALL, "min_bm25": None}})
        out = []
        for q in qs:
            self.recorder.log.clear()
            V.call_with_history(pipe.answer, q)
            self.guard()
            if not self.recorder.log:   # chặn trước truy hồi (thông tin cá nhân): không đi qua cổng, không dùng để chọn ngưỡng
                continue
            res, query = self.recorder.log[-1]["res"], self.recorder.log[-1]["query"]
            out.append({"id": q["id"], "norm": norm, "expected": E.expected_behavior(q), "query": query, "dense": res.max_dense_cosine,
                        "bm25": res.max_bm25, "n_terms": res.n_query_terms})
        return out

    def run(self, name: str, v2: dict, qs: list[dict], judge: bool = True) -> tuple[list[dict], list[dict]]:
        pipe, last = self.pipeline(v2)
        recs, retr = [], []
        for i, q in enumerate(qs, 1):
            saved, t = self.clock.saved, time.perf_counter()
            keep: dict = {}
            orig = pipe.answer

            def timed(*a, _orig=orig, **k):
                t0 = time.perf_counter()
                r = _orig(*a, **k)
                keep.update(secs=time.perf_counter() - t0, result=r)
                return r

            # judge chạy trong evaluate_question: đo riêng thời gian của answer
            timed.__signature__ = inspect.signature(orig)
            pipe.answer = timed
            try:
                rec, rr = V.evaluate_question(q, name, pipe, last, self.recorder, self.ix, self.judge if judge else None)
            finally:
                pipe.answer = orig
            rec["latency_s"] = round(keep["secs"] + (self.clock.saved - saved), 4)
            r = keep["result"]
            rec["pre"] = {k: r.retrieval.get(k) for k in ("rewrite", "normalize") if getattr(r, "retrieval", None) and r.retrieval.get(k)}
            gate = (r.checks or {}).get("relevance_gate") or {}
            rec["gate"] = {k: gate.get(k) for k in ("max_dense_cosine", "max_bm25", "n_query_terms", "bm25_per_term")}
            recs.append(rec)
            retr.append(rr)
            self.guard()
            print(f"  [{name} {i:3d}/{len(qs)}] {q['id']} {rec['expected']}->{rec['actual']}({rec['reason'] or '-'}) spent={self.spent():.3f}")
        return recs, retr


def dump_jsonl(path: Path, rows) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows), encoding="utf-8")


def table(rows: list[tuple[str, dict]]) -> list[str]:
    L = ["| hệ thống | n | đúng | accuracy | refuse_correct | refuse_wrong | judge TB (n) | number_recall | R@budget | chi phí USD | latency p50 s |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name, m in rows:
        L.append(f"| {name} | {m['n']} | {m['n_correct']} | {f3(m['accuracy'])} | {m['refuse_correct_n']}/{m['n_refuse']} | {f3(m['refuse_wrong'])} | "
                 f"{f3(m['judge'])} ({m['judge_n']}) | {f3(m['number_recall'])} | {f3(m['recall_budget'], 4)} | {m['cost_usd']:.4f} | {f3(m['latency_p50'], 2)} |")
    return L


def run_dev(yes: bool) -> None:
    plan_committed()
    dev, dev2, meta = dev_sets()
    qs = dev + dev2
    n_cells = len(V2.NORMS) * len(V2.GATES) + 1
    n_ans = sum(E.expected_behavior(q) == "answer" for q in qs)
    price = llm_config()["price_per_1m_tokens"]
    gen = len(qs) * 3 * (2 * 2500 * price["input"] + 600 * price["output"]) / 1e6      # mỗi câu tối đa 3 truy vấn khác nhau, mỗi truy vấn <= 2 lần gọi
    judge = n_ans * 4 * (900 * E.JUDGE_PRICE["input"] + 700 * E.JUDGE_PRICE["output"]) / 1e6
    print(f"Cổng đạt: dev {len(dev)} câu, dev2 {len(dev2)} câu; {n_cells} hệ thống (lời gọi giống hệt dùng lại).")
    print(f"[DRY-RUN] ước tính cận trên: trả lời ≈ {gen:.3f} USD + judge ≈ {judge:.3f} USD = {gen + judge:.3f} USD (trần chung {MAX_COST_USD} USD, đã dùng {spent_before():.4f})")
    if spent_before() + gen + judge > MAX_COST_USD:
        raise SystemExit("Dừng: ước tính vượt trần.")
    if not yes:
        print("Chưa chạy. Thêm --yes.")
        return
    out = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}_v2_dev"
    out.mkdir(parents=True, exist_ok=False)
    b = Bench(out.name)
    signals, thresholds = [], {}
    for norm in V2.NORMS:
        s = b.signals(norm, qs)
        signals += s
        thresholds[norm] = V2.pick_thresholds(s)
        print(f"[ngưỡng {norm}] g1/g2 = {thresholds[norm]['g2']}")
    dump_jsonl(out / "signals.jsonl", signals)
    (out / "thresholds.json").write_text(json.dumps(thresholds, ensure_ascii=False, indent=1), encoding="utf-8")

    systems = {V2.BASELINE: V2.V1_CONFIG, **{V2.cell_name(n, g): V2.v2_config(n, g, thresholds) for n in V2.NORMS for g in V2.GATES}}
    recs, retr = {}, {}
    for name, cfg in systems.items():
        recs[name], retr[name] = b.run(name, cfg, qs)
        dump_jsonl(out / f"per_question_{name}.jsonl", recs[name])
        dump_jsonl(out / f"retrieval_{name}.jsonl", retr[name])

    dev_ids, dev2_ids = {q["id"] for q in dev}, {q["id"] for q in dev2}
    sub = lambda name, ids: V2.system_metrics([r for r in recs[name] if r["id"] in ids], [r for r in retr[name] if r["id"] in ids])  # noqa: E731
    all_m = {n: V2.system_metrics(recs[n], retr[n]) for n in systems}
    dev_m, dev2_m = {n: sub(n, dev_ids) for n in systems}, {n: sub(n, dev2_ids) for n in systems}
    cells = [n for n in systems if n != V2.BASELINE]
    sel = V2.select({n: all_m[n] for n in cells}, all_m[V2.BASELINE], {n: dev_m[n]["recall_budget"] for n in cells}, dev_m[V2.BASELINE]["recall_budget"])
    win = sel["winner"]
    norm, gate = win.split("_")
    selection = {**sel, "normalize": norm, "gate": gate, "thresholds": thresholds[norm], "v2_config": V2.v2_config(norm, gate, thresholds),
                 "metrics": {"all": all_m, "dev": dev_m, "dev2": dev2_m}}
    (out / "selection.json").write_text(json.dumps(selection, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / "config.json").write_text(json.dumps({**meta, "git_head": git_head(), "model": b.base["model"], "spent_usd": b.spent(),
                                                 "systems": systems}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    L = [f"# Chọn v2 trên dev ∪ dev2 — run `{out.name}`", "",
         f"- dev {len(dev)} câu (`{meta['dev']['sha256'][:12]}…`), dev2 {len(dev2)} câu (`{meta['dev2']['sha256'][:12]}…`); git {git_head()}; mô hình {b.base['model']}.",
         f"- Chi phí thực chi: {b.spent():.4f} USD (lời gọi giống hệt giữa các ô được dùng lại; cột chi phí là chi phí nếu chạy riêng hệ thống đó).",
         "- R@budget: câu mong đợi answer, trên truy vấn hệ thống thực dùng. latency: đã cộng lại thời gian của lời gọi dùng lại.",
         "- G1/G2 chọn ngưỡng và chấm trên cùng tập nên thiên lạc quan so với G0. dev2 chỉ 15 câu: đọc kèm n.", "",
         f"## Kết quả chọn: **{win}**", "", f"- {sel['reason']}", f"- Đạt ràng buộc: {', '.join(sel['eligible']) or 'không có'}"]
    L += [f"- Loại {n}: {'; '.join(w)}" for n, w in sorted(sel["rejected"].items())]
    L += ["", "## Ngưỡng cổng chọn trên dev ∪ dev2", "", "| chuẩn hóa | g1/g2 dense | g2 bm25/term | refuse bị chặn (dense) | refuse bị chặn (bm25/term) |", "|---|---|---|---|---|"]
    for n in V2.NORMS:
        t, d = thresholds[n], thresholds[n]["chi_tiet"]
        L.append(f"| {n} | {t['g2']['min_dense_cosine']} | {t['g2']['min_bm25_per_term']} | {f3((d['dense'] or {}).get('refuse_correct'))} | {f3((d['bm25_per_term'] or {}).get('refuse_correct'))} |")
    for title, m in (("dev ∪ dev2", all_m), ("dev (48)", dev_m), ("dev2 (15)", dev2_m)):
        L += ["", f"## {title}", ""] + table([(n, m[n]) for n in systems])
    L += ["", "## dev2 theo nhom (số câu đúng / số câu)", ""]
    groups = sorted({r["nhom"] for r in recs[V2.BASELINE] if r["nhom"]})
    L += ["| hệ thống | " + " | ".join(groups) + " |", "|---|" + "---|" * len(groups)]
    for n in systems:
        cells_ = []
        for g in groups:
            rs = [r for r in recs[n] if r["nhom"] == g]
            cells_.append(f"{sum(r['expected'] == r['actual'] for r in rs)}/{len(rs)}")
        L.append(f"| {n} | " + " | ".join(cells_) + " |")
    L += config_lines({V2.BASELINE: systems[V2.BASELINE], f"v2 (đã chọn: {win})": selection["v2_config"]})
    (out / "summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))
    print(f"Xong: {out}")


def load_selection(run_dir: str) -> dict:
    p = Path(run_dir) / "selection.json"
    if not p.exists():
        raise SystemExit(f"Dừng: không có {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def run_test2(selection_dir: str, yes: bool, infra_retry: str | None) -> None:
    sel = load_selection(selection_dir)
    qs, meta = eval_test2.gates("test2")   # sha TEST2_FROZEN + FROZEN d + kế hoạch đã commit
    n_ans = sum(E.expected_behavior(q) == "answer" for q in qs)
    print(f"Cổng đạt: test2 {len(qs)} câu (sha {meta['sha256'][:12]}…); v2 = A + {sel['winner']}; answer {n_ans}.")
    est = len(qs) * 2 * 0.002 + n_ans * 2 * 0.004
    print(f"[DRY-RUN] ước tính cận trên ≈ {est:.3f} USD (trần chung {MAX_COST_USD} USD, đã dùng {spent_before():.4f})")
    if spent_before() + est > MAX_COST_USD:
        raise SystemExit("Dừng: ước tính vượt phần còn lại của trần.")
    if eval_test2.LOCK.exists() and not infra_retry:
        raise SystemExit(f"Dừng: test2 đã chạy ({eval_test2.LOCK.read_text(encoding='utf-8')[:200]}).")
    if not yes:
        print("Chưa chạy, chưa khóa. Thêm --yes (chạy MỘT LẦN).")
        return
    out = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}_v2_TEST2"
    b = Bench(out.name)                    # dựng xong mới khóa: lỗi khởi động không tiêu mất lượt chạy
    eval_test2.take_lock(meta, infra_retry)   # MỘT lần cho cả v1 và v2
    out.mkdir(parents=True, exist_ok=False)
    systems = {"v1": V2.V1_CONFIG, "v2": sel["v2_config"]}
    recs, retr = {}, {}
    for name, cfg in systems.items():
        recs[name], retr[name] = b.run(name, cfg, qs)
        dump_jsonl(out / f"per_question_{name}.jsonl", recs[name])
        dump_jsonl(out / f"retrieval_{name}.jsonl", retr[name])
    m = {n: V2.system_metrics(recs[n], retr[n]) for n in systems}
    diff = V2.paired_diff(recs["v1"], recs["v2"])
    report = V.summary_md({"split": "test2", "run": out.name, "n": meta["n"], "sha256": meta["sha256"], "history_supported": True,
                           "notes": ["v1 = cấu hình đóng băng; v2 = A + " + sel["winner"] + " (chọn trên dev ∪ dev2, run " + Path(selection_dir).name + ").",
                                     "Khai báo rò rỉ: xem docs/eval_plan_v2.md mục 1.", f"Chi phí thực chi {b.spent():.4f} USD."]}, recs, retr["v2"])
    extra = ["", "## 5. v1 so với v2", ""] + table([(n, m[n]) for n in systems])
    extra += ["", "Truy hồi theo nhom (truy vấn hệ thống thực dùng):", "", "| nhóm | hệ thống | n chấm | " + " | ".join(V.METRICS) + " |", "|---|---|---|" + "---|" * len(V.METRICS)]
    for g, _ in V.groups(retr["v1"]):
        for n in systems:
            s_ = V.retrieval_means(dict(V.groups(retr[n]))[g])
            extra.append(f"| {g} | {n} | {s_['n']} | " + " | ".join(f3(s_[k]) for k in V.METRICS) + " |")
    extra += config_lines(systems)
    extra += ["", f"- Accuracy v1: {E.fmt_ci(E.ci_values(recs['v1'])['accuracy'])}; v2: {E.fmt_ci(E.ci_values(recs['v2'])['accuracy'])} (bootstrap 1000, seed 42)",
              f"- Hiệu ghép cặp accuracy v2 − v1: {E.fmt_ci(diff)}"]
    (out / "summary.md").write_text(report + "\n" + "\n".join(extra) + "\n", encoding="utf-8")
    (out / "config.json").write_text(json.dumps({"meta": meta, "git_head": git_head(), "selection": Path(selection_dir).name, "systems": systems,
                                                 "metrics": m, "paired_diff": diff, "spent_usd": b.spent()}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print("\n".join(extra))
    print(f"Xong: {out}")


def run_posthoc(selection_dir: str, yes: bool) -> None:
    sel = load_selection(selection_dir)
    plan_committed()
    rows, _ = eval_e2e.gates()
    fz = eval_e2e.frozen_set_sha(ROOT / "data" / "eval" / "TESTSET_FROZEN.md", "test")
    cur = T.split_fingerprint(rows, "test")
    if cur["sha256"] != fz["sha256"]:
        raise SystemExit("Dừng: tập test cũ lệch TESTSET_FROZEN.md")
    ids = set(cur["ids"])
    qs = sorted((r for r in rows if r["id"] in ids), key=lambda r: r["id"])
    n_ans = sum(E.expected_behavior(q) == "answer" for q in qs)
    est = len(qs) * 0.002 + n_ans * 0.004
    print(f"Cổng đạt: test cũ {len(qs)} câu (POST-HOC); v2 = A + {sel['winner']}. Ước tính cận trên ≈ {est:.3f} USD (trần chung {MAX_COST_USD}, đã dùng {spent_before():.4f}).")
    if spent_before() + est > MAX_COST_USD:
        raise SystemExit("Dừng: ước tính vượt phần còn lại của trần.")
    if not yes:
        print("Chưa chạy. Thêm --yes.")
        return
    out = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}_v2_TEST_posthoc"
    b = Bench(out.name)
    out.mkdir(parents=True, exist_ok=False)
    recs, retr = b.run("v2", sel["v2_config"], qs)
    dump_jsonl(out / "per_question_v2.jsonl", recs)
    dump_jsonl(out / "retrieval_v2.jsonl", retr)
    m = V2.system_metrics(recs, retr)
    L = [f"# v2 trên test cũ (120 câu) — POST-HOC — run `{out.name}`", "",
         "**Post-hoc:** tập test cũ đã được dùng để báo cáo v1; chạy lại chỉ để kiểm không thoái lui, KHÔNG dùng để chọn hay chỉnh tham số.",
         f"v2 = A + {sel['winner']}. Mốc v1 đã công bố (run `20261130-085328_e2e_TEST`): accuracy 0.842, refuse_correct 14/15, refuse_wrong 0.16, judge 1.690, number_recall 0.901.", ""]
    L += table([("v2 (post-hoc)", m)])
    L += ["", f"- Accuracy: {E.fmt_ci(E.ci_values(recs)['accuracy'])} (bootstrap 1000, seed 42); chi phí thực chi {b.spent():.4f} USD."]
    base = RUNS / "20261130-085328_e2e_TEST" / "per_question.jsonl"
    if base.exists():
        v1 = [r for r in (json.loads(x) for x in base.read_text(encoding="utf-8").splitlines() if x.strip()) if r.get("mode") == "v5_fuzzy"]
        got = {r["id"]: r["expected"] == r["actual"] for r in recs}
        better = [r["id"] for r in v1 if r["id"] in got and got[r["id"]] and r["expected"] != r["actual"]]
        worse = [r["id"] for r in v1 if r["id"] in got and not got[r["id"]] and r["expected"] == r["actual"]]
        L += [f"- So từng câu với run v1 đó (n={len(v1)}): v2 đúng thêm {len(better)} ({', '.join(better) or '-'}), sai thêm {len(worse)} ({', '.join(worse) or '-'}).",
              f"- Hiệu ghép cặp accuracy v2 − v1: {E.fmt_ci(V2.paired_diff(v1, recs))}"]
    L += config_lines({"v2": sel["v2_config"]})
    (out / "summary.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    (out / "config.json").write_text(json.dumps({"posthoc": True, "git_head": git_head(), "selection": Path(selection_dir).name, "v2_config": sel["v2_config"],
                                                 "metrics": m, "spent_usd": b.spent()}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print("\n".join(L))
    print(f"Xong: {out}")


def main() -> None:
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["dev", "test2", "posthoc"])
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--selection", metavar="RUN_DIR", help="thư mục run _v2_dev (cho test2, posthoc)")
    ap.add_argument("--infra-retry", metavar="LY_DO", help="chạy lại test2 chỉ khi lỗi hạ tầng")
    a = ap.parse_args()
    if a.step == "dev":
        return run_dev(a.yes)
    if not a.selection:
        raise SystemExit("Thiếu --selection RUN_DIR")
    return run_test2(a.selection, a.yes, a.infra_retry) if a.step == "test2" else run_posthoc(a.selection, a.yes)


if __name__ == "__main__":
    main()
