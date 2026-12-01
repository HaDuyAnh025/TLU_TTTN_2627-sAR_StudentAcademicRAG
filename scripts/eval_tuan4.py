"""Ablation Tuần 4 trên c2 (xem docs/eval_plan_final.md mục 6).

    python scripts/eval_tuan4.py --stage dev                 # DEV: mốc hybrid + hybrid_linear + hybrid_mmr + 3 reranker; chọn alpha/lambda; xét điều kiện thay
    python scripts/eval_tuan4.py --stage test --posthoc      # TEST post-hoc, MỘT lần, với alpha/lambda đã chọn trên dev (không tính vào TEST_RUN_LOCK)

Precision@k: tỉ lệ chunk trong top-k cùng doc_id và giao ký tự với ít nhất một span vàng. n_docs_top5: số doc_id khác nhau trong top-5.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.config import ROOT, load_config  # noqa: E402
from rag.evaluation import retrieval_eval as E  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402

RUNS = ROOT / "data" / "eval" / "runs"
RERANKERS = ("bge_onnx", "ms_marco_minilm", "minilm_biencoder")
ALPHAS, LAMBDAS = (0.3, 0.5, 0.7), (0.5, 0.7, 0.85)


def cfgs(alpha: list[float], lam: list[float]):
    out = [("hybrid", "hybrid", {})]
    out += [(f"hybrid_linear a={a}", "hybrid_linear", {"alpha": a}) for a in alpha]
    out += [(f"hybrid_mmr l={l}", "hybrid_mmr", {"mmr_lambda": l, "mmr_pool": 30, "mmr_relevance": "rrf"}) for l in lam]
    out += [(f"hybrid_rerank {r}", "hybrid_rerank", {"reranker": r, "n_rerank": 10, "max_length": 256}) for r in RERANKERS]
    return out


def precision(q: dict, ranked_ids: list[str], ix, k: int) -> float:
    top = ranked_ids[:k]
    if not top:
        return 0.0
    hit = 0
    for c in top:
        rec = ix.chunks.get(c)
        if not rec or rec["cs"] is None:
            continue
        if any(rec["doc_id"] == s["doc_id"] and rec["cs"] < s["char_end"] and s["char_start"] < rec["ce"] for s in q["expected"]):
            hit += 1
    return hit / k


def boot(vals: list[float], n: int = 1000, seed: int = 42):
    rng = random.Random(seed)
    k = len(vals)
    ms = sorted(sum(vals[rng.randrange(k)] for _ in range(k)) / k for _ in range(n))
    return sum(vals) / k, ms[int(0.025 * n)], ms[int(0.975 * n) - 1]


def pct(v: list[float], p: float) -> float:
    s = sorted(v)
    return s[min(len(s) - 1, int(p * len(s)))]


def run(qs: list[dict], configs, out: Path, title: str, note: str) -> list[dict]:
    from rag.embedding.qdrant_store import connect
    from rag.embedding.settings import embedding_config
    from rag.retrieval.dense import QueryEmbedder
    from rag.retrieval.retriever import Retriever
    from rag.retrieval.settings import retrieval_config
    ecfg, rcfg = embedding_config(), retrieval_config()
    rt = Retriever(ecfg, rcfg, client=connect(ecfg["qdrant"]["url"]), embedder=QueryEmbedder(ecfg))
    ix = E.ChunkIndex.load(ecfg["chunks"]["c2"], None)
    from rag.evaluation.testset_gen import load_doc_meta, quy_che_versions
    version_docs = set(quy_che_versions(load_doc_meta()).values())
    out.mkdir(parents=True, exist_ok=True)
    recs: list[dict] = []
    # warm-up: nạp mô hình/reranker, không tính vào độ trễ
    for label, mode, params in configs:
        rt.retrieve(qs[0]["question"], "c2", mode, qs[0].get("user_ctx") or None, params=params or None)
    with (out / "per_question.jsonl").open("w", encoding="utf-8") as f:
        for label, mode, params in configs:
            t0 = time.time()
            for q in qs:
                res = rt.retrieve(q["question"], "c2", mode, q.get("user_ctx") or None, params=params or None)
                ranked = res.candidates.get("ranked") or []
                ids = [r["chunk_id"] for r in ranked]
                m = E.score_question(q, ids, (res.context or {}).get("items") or [], ix, 0.5, "char", ks=(1, 3, 5, 10))
                rec = {"id": q["id"], "label": label, "mode": mode, "params": params, "doc_type": q["doc_type"], "human": q.get("created_by") == "human" or q.get("source") == "human",
                       "metrics": {k: m[k] for k in ("recall@1", "recall@5", "recall@10", "mrr", "recall@budget")},
                       "p1": precision(q, ids, ix, 1), "p3": precision(q, ids, ix, 3), "p5": precision(q, ids, ix, 5),
                       "n_docs_top5": len({r["doc_id"] for r in ranked[:5]}),
                       "retrieve_s": sum(v for k, v in res.timings.items() if k in ("dense", "sparse", "fusion")), "rerank_s": res.timings.get("rerank"),
                       "total_s": sum(res.timings.values())}
                recs.append(rec)
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            print(f"  {label}: {len(qs)} câu, {time.time() - t0:.0f}s", flush=True)
    return recs


def table(recs: list[dict], configs, qn: int, base_label: str = "hybrid"):
    by = {}
    for r in recs:
        by.setdefault(r["label"], {})[r["id"]] = r
    rows = []
    base = by[base_label]
    for label, mode, params in configs:
        d = by[label]
        mean = lambda f: sum(f(r) for r in d.values()) / len(d)  # noqa: E731
        bm = boot([r["metrics"]["recall@budget"] for r in d.values()])
        mm = boot([r["metrics"]["mrr"] for r in d.values()])
        ids = sorted(set(d) & set(base))
        dB = boot([d[i]["metrics"]["recall@budget"] - base[i]["metrics"]["recall@budget"] for i in ids])
        dM = boot([d[i]["metrics"]["mrr"] - base[i]["metrics"]["mrr"] for i in ids])
        tot = [r["total_s"] for r in d.values()]
        rows.append({"label": label, "n": len(d), "r1": mean(lambda r: r["metrics"]["recall@1"]), "r5": mean(lambda r: r["metrics"]["recall@5"]), "r10": mean(lambda r: r["metrics"]["recall@10"]),
                     "mrr": mm, "rb": bm, "p1": mean(lambda r: r["p1"]), "p3": mean(lambda r: r["p3"]), "p5": mean(lambda r: r["p5"]), "nd5": mean(lambda r: r["n_docs_top5"]),
                     "p50": pct(tot, 0.5), "p95": pct(tot, 0.95), "dB": dB, "dM": dM})
    return rows


def md(rows: list[dict]) -> list[str]:
    L = ["| cấu hình | n | R@1 | R@5 | R@10 | MRR [95% CI] | R@budget [95% CI] | P@1 | P@3 | P@5 | n_docs_top5 | p50 (s) | p95 (s) | ΔR@budget vs hybrid [95% CI] | ΔMRR vs hybrid [95% CI] |", "|" + "---|" * 15]
    for r in rows:
        ci = lambda t: f"{t[0]:.3f} [{t[1]:.3f}; {t[2]:.3f}]"  # noqa: E731
        sg = lambda t: f"{t[0]:+.3f} [{t[1]:+.3f}; {t[2]:+.3f}]"  # noqa: E731
        L.append(f"| {r['label']} | {r['n']} | {r['r1']:.3f} | {r['r5']:.3f} | {r['r10']:.3f} | {ci(r['mrr'])} | {ci(r['rb'])} | {r['p1']:.3f} | {r['p3']:.3f} | {r['p5']:.3f} | {r['nd5']:.2f} | {r['p50']:.3f} | {r['p95']:.3f} | {sg(r['dB'])} | {sg(r['dM'])} |")
    return L


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=["dev", "test"], required=True)
    ap.add_argument("--posthoc", action="store_true", help="bắt buộc với --stage test")
    ap.add_argument("--dev-run", help="thư mục run dev (cho --stage test: lấy alpha/lambda đã chọn)")
    a = ap.parse_args()
    if a.stage == "test" and not a.posthoc:
        raise SystemExit("TEST chỉ chạy dưới dạng post-hoc: thêm --posthoc")
    rows = T.load_questions(ROOT / "data" / "eval" / "questions.jsonl")
    chunks = ROOT / "data" / "processed" / "chunks"
    ecfg = load_config("embedding")
    E.check_index_gate(chunks / "FROZEN.md", ROOT / ecfg["usage_log"], chunks, files=["c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl", "c2_novlm_chunks.jsonl"])
    split = a.stage
    qs = [q for q in rows if q["review"]["status"] in T.SCORED and q.get("split") == split and q["expected_behavior"] == "answer"]
    fz = (ROOT / "data" / "eval" / ("DEV_FROZEN.md" if split == "dev" else "TESTSET_FROZEN.md")).read_text(encoding="utf-8")
    sha = re.search(r"`([0-9a-f]{64})`", fz).group(1)
    fp = T.split_fingerprint(rows, split)
    if fp["sha256"] != sha:
        raise SystemExit(f"Dừng: tập {split} lệch FROZEN ({fp['sha256'][:8]} != {sha[:8]})")
    print(f"{split}: {len(qs)} câu answer, sha khớp {sha[:8]}…; index khớp FROZEN")
    ts = time.strftime("%Y%m%d-%H%M%S")
    if split == "dev":
        out = RUNS / f"{ts}_tuan4_dev"
        configs = cfgs(list(ALPHAS), list(LAMBDAS))
        recs = run(qs, configs, out, "dev", "")
        tb = table(recs, configs, len(qs))
        by = {r["label"]: r for r in tb}
        best = lambda pre: max([r for r in tb if r["label"].startswith(pre)], key=lambda r: (round(r["rb"][0], 6), r["mrr"][0]))  # noqa: E731
        bl, bm = best("hybrid_linear"), best("hybrid_mmr")
        sel = {"alpha": float(bl["label"].split("=")[1]), "mmr_lambda": float(bm["label"].split("=")[1])}
        base = by["hybrid"]
        verdict = []
        for r in tb[1:]:
            dB, dM, p50 = r["dB"][0], r["dM"][0], r["p50"]
            ok = dB >= 0.03 - 1e-9 and dM >= -1e-9 and p50 <= 1.0
            verdict.append((r["label"], dB, dM, p50, ok))
        L = [f"# Ablation Tuần 4 trên DEV — run `{out.name}`", "", f"- c2, {len(qs)} câu answer của dev (sha `{sha[:16]}…` khớp DEV_FROZEN); index khớp FROZEN_2026-11-29d. Quy tắc và điều kiện thay đã khai báo ở `docs/eval_plan_final.md` mục 6 (commit trước khi chạy).",
             "- Quy ước: Precision@k = tỉ lệ chunk top-k cùng doc_id và giao ký tự với ít nhất một span vàng; n_docs_top5 = số doc_id khác nhau trong top-5; latency = tổng retrieve+embed+rerank+context mỗi câu, sau warm-up.", "",
             "## Kết quả", ""] + md(tb) + ["", "## Tham số chọn trên dev (R@budget cao nhất; hòa thì MRR cao hơn)", "",
             f"- hybrid_linear: **alpha = {sel['alpha']}**", f"- hybrid_mmr: **mmr_lambda = {sel['mmr_lambda']}** (mmr_pool 30, relevance rrf)", "",
             "## Điều kiện thay hệ thống chính (ΔR@budget ≥ +0.03, ΔMRR ≥ 0, p50 ≤ 1 s; chỉ trên dev)", "", "| cấu hình | ΔR@budget | ΔMRR | p50 (s) | kết luận |", "|---|---|---|---|---|"]
        L += [f"| {l} | {b:+.3f} | {m:+.3f} | {p:.3f} | {'ĐẠT' if ok else 'KHÔNG đạt'} |" for l, b, m, p, ok in verdict]
        (out / "summary.md").write_text("\n".join(L), encoding="utf-8")
        (out / "config.json").write_text(json.dumps({"stage": "dev", "selected": sel, "dev_sha": sha, "verdict": verdict}, ensure_ascii=False, indent=1), encoding="utf-8")
        print("Xong", out / "summary.md", sel)
    else:
        dev_dir = Path(a.dev_run) if a.dev_run else sorted(RUNS.glob("*_tuan4_dev"))[-1]
        sel = json.loads((dev_dir / "config.json").read_text(encoding="utf-8"))["selected"]
        out = RUNS / f"{ts}_tuan4_TEST_posthoc"
        configs = [c for c in cfgs([sel["alpha"]], [sel["mmr_lambda"]])]
        recs = run(qs, configs, out, "test", "")
        tb = table(recs, configs, len(qs))
        L = [f"# Ablation Tuần 4 trên TEST (POST-HOC) — run `{out.name}`", "", "> **Post-hoc, không dùng để chọn tham số** và không dùng cho quyết định thay hệ thống chính (quyết định chỉ xét trên DEV). Không tính vào TEST_RUN_LOCK.", "",
             f"- c2, {len(qs)} câu answer của test (sha `{sha[:16]}…` khớp TESTSET_FROZEN); tham số từ dev ({dev_dir.name}): alpha {sel['alpha']}, mmr_lambda {sel['mmr_lambda']}.", "- Độ trễ đo sau warm-up; máy phải rảnh khi chạy (xem ghi chú trong báo cáo).", "", "## Kết quả", ""] + md(tb)
        (out / "summary.md").write_text("\n".join(L), encoding="utf-8")
        (out / "config.json").write_text(json.dumps({"stage": "test_posthoc", "selected": sel, "test_sha": sha, "dev_run": dev_dir.name}, ensure_ascii=False, indent=1), encoding="utf-8")
        print("Xong", out / "summary.md")


if __name__ == "__main__":
    main()
