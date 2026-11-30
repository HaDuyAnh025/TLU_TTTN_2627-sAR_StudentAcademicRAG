"""Chấm truy hồi trên TEST đúng theo docs/eval_plan_final.md, MỘT LẦN (kết quả test chỉ để báo cáo, không dùng để chọn/chỉnh tham số).

    python scripts/eval_retrieval_test.py            # chỉ kiểm cổng (preflight), KHÔNG chạy
    python scripts/eval_retrieval_test.py --final    # chạy thật -> data/eval/runs/<ts>_TEST/{summary.md, per_question.jsonl, config.json}

Chạy lại chỉ khi lần trước hỏng vì hạ tầng: thêm --rerun-reason "lý do" (ghi vào summary). Không chạy lại vì kết quả.
Danh sách chạy (theo plan): c1/c2/c3 x {hybrid, bm25}; c2 x hybrid_rerank (ONNX int8, n_rerank 10, max_length 256); c2_novlm so với c2 trên câu ctdt (hybrid, chấm theo token).
Cổng từ chối dùng ngưỡng CỐ ĐỊNH 0.4640 / 18.04 (chốt trên dev), không tìm ngưỡng mới.
"""
from __future__ import annotations

import argparse
import copy
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.config import ROOT, load_config  # noqa: E402
from rag.evaluation import retrieval_eval as E  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402

PLAN = ROOT / "docs" / "eval_plan_final.md"
TH_DENSE, TH_BM25 = 0.4640, 18.04
MAIN = ("c2", "hybrid")
GRID = [(c, m) for c in ("c1", "c2", "c3") for m in ("hybrid", "bm25")] + [("c2", "hybrid_rerank")]
METRICS3 = ("recall@5", "mrr", "recall@budget")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def preflight(rows: list[dict]) -> dict:
    out: dict = {}
    fz = (ROOT / "data" / "eval" / "TESTSET_FROZEN.md").read_text(encoding="utf-8")
    m = re.search(r"sha256[^`]*`([0-9a-f]{64})`", fz)
    n = re.search(r"Số câu test: \*\*(\d+)\*\*", fz)
    cur = T.split_fingerprint(rows, "test")
    ok_test = bool(m) and m.group(1) == cur["sha256"] and int(n.group(1)) == cur["n"]
    print(f"[1] TESTSET_FROZEN sha {m.group(1)[:8] if m else '?'}… {'KHỚP' if ok_test else 'LỆCH'} tập test hiện tại ({cur['n']} câu, sha {cur['sha256'][:8]}…)")
    if not ok_test:
        raise SystemExit("Dừng: tập test lệch TESTSET_FROZEN.md")
    out["test"] = {"sha256": cur["sha256"], "n": cur["n"]}
    ecfg = load_config("embedding")
    chunks = ROOT / "data" / "processed" / "chunks"
    gate = E.check_index_gate(chunks / "FROZEN.md", ROOT / ecfg["usage_log"], chunks, files=["c1_chunks.jsonl", "c2_chunks.jsonl", "c3_chunks.jsonl", "c2_novlm_chunks.jsonl"])
    d = ROOT / "docs" / "frozen" / "FROZEN_2026-11-29d.md"
    fz_sha = E.sha256_file(chunks / "FROZEN.md")
    ok_d = d.exists() and E.sha256_file(d) == fz_sha
    print(f"[2] sha index khớp FROZEN.md (cổng index đạt); FROZEN.md {'=' if ok_d else '!='} docs/frozen/FROZEN_2026-11-29d.md (sha {fz_sha[:8]}…)")
    if not ok_d:
        raise SystemExit("Dừng: FROZEN.md không phải bản FROZEN_2026-11-29d")
    out["index"] = {"frozen_sha": fz_sha, "gate": gate}
    commit = git("log", "-1", "--format=%h %s", "--", "docs/eval_plan_final.md")
    dirty = git("status", "--porcelain", "--", "docs/eval_plan_final.md")
    print(f"[3] docs/eval_plan_final.md commit: {commit}; {'đã commit, không có thay đổi chưa commit' if not dirty else 'CÓ THAY ĐỔI CHƯA COMMIT: ' + dirty}")
    if dirty or not commit:
        raise SystemExit("Dừng: eval_plan_final.md chưa commit")
    out["plan_commit"] = commit
    # cấu hình chạy phải đúng như plan
    llm, ret = load_config("llm"), load_config("retrieval")
    checks = {
        "retrieval chính = c2 + hybrid": llm["retrieval"] == {"config": "c2", "mode": "hybrid"},
        f"cổng: min_dense_cosine = {TH_DENSE}": abs(llm["refusal"]["min_dense_cosine"] - TH_DENSE) < 1e-9,
        f"cổng: min_bm25 = {TH_BM25}": abs(llm["refusal"]["min_bm25"] - TH_BM25) < 1e-9,
        "v5_json_quote": llm["version_decision"] == "v5_json_quote",
        "so khớp fuzzy, ngưỡng 90": llm["version_decision_quote_match"] == "fuzzy" and llm["quote_fuzzy_threshold"] == 90,
        "prompt v4": llm["prompt_version"] == "v4",
        "không boost thời gian": not (ret.get("time_boost") or {}).get("enabled", False),
        "rerank của ablation: onnx int8, n_rerank 10, max_length 256 (script ghi đè cấu hình mặc định torch 20/512, như run dev)": True,
        "context budget 1500 token": ret["context_budget_tokens"] == 1500,
    }
    for k, v in checks.items():
        print(f"    - {k}: {'ĐÚNG' if v else 'SAI'}")
    if not all(checks.values()):
        raise SystemExit("Dừng: cấu hình hiện tại khác eval_plan_final.md")
    out["config_checks"] = checks
    return out


def tags_of(q: dict) -> set[str]:
    t = {"human" if (q.get("created_by") == "human" or q.get("source") == "human") else "llm"}
    if (q.get("user_ctx") or {}).get("khoa"):
        t.add("phu_thuoc_khoa")
    if "ctdt_vlm" in q.get("flags", []):
        t.add("ctdt_vlm")
    return t


def boot_ci(vals: list[float], n: int = 1000, seed: int = 42) -> tuple[float, float, float]:
    rng = random.Random(seed)
    k = len(vals)
    means = sorted(sum(vals[rng.randrange(k)] for _ in range(k)) / k for _ in range(n))
    return sum(vals) / k, means[int(0.025 * n)], means[int(0.975 * n) - 1]


def boot_diff(a: dict[str, float], b: dict[str, float], n: int = 1000, seed: int = 42) -> tuple[float, float, float, int]:
    ids = sorted(set(a) & set(b))
    d = [a[i] - b[i] for i in ids]
    m, lo, hi = boot_ci(d, n, seed)
    return m, lo, hi, len(ids)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--final", action="store_true", help="chạy thật (mặc định chỉ kiểm cổng)")
    ap.add_argument("--rerun-reason", help="chỉ dùng khi lần chạy trước hỏng vì HẠ TẦNG; ghi vào summary")
    ap.add_argument("--smoke", action="store_true", help="chạy thử đường ống trên 4+3 câu của DEV vào thư mục *_SMOKE (không chạm test)")
    a = ap.parse_args()
    rows = T.load_questions(ROOT / "data" / "eval" / "questions.jsonl")
    pre = preflight(rows) if not a.smoke else {"test": {"n": 0, "sha256": "smoke"}, "index": {"frozen_sha": "smoke"}, "plan_commit": "smoke", "config_checks": {}}
    prev = sorted(p.name for p in (ROOT / "data" / "eval" / "runs").glob("*_TEST") if re.fullmatch(r"\d{8}-\d{6}_TEST", p.name))   # chỉ lần chạy truy hồi (không tính *_e2e_TEST)
    if prev and not a.rerun_reason and not a.smoke:
        raise SystemExit(f"Dừng: đã có lần chạy test {prev}. Test chỉ chạy MỘT lần; chỉ chạy lại khi hỏng vì hạ tầng (--rerun-reason).")
    if not a.final:
        print("Preflight đạt. Thêm --final để chạy.")
        return

    sp = "dev" if a.smoke else "test"
    kept = [q for q in rows if q["review"]["status"] in T.SCORED and q.get("split") == sp]
    qs = [q for q in kept if q["expected_behavior"] == "answer"]
    oos = [q for q in kept if q["expected_behavior"] == "refuse"]
    if a.smoke:
        qs = [q for q in qs if q["doc_type"] == "ctdt"][:2] + [q for q in qs if q["doc_type"] != "ctdt"][:3]
        oos = oos[:3]
    n_clar = sum(1 for q in kept if q["expected_behavior"].startswith("ask_clarify"))
    from rag.evaluation.testset_gen import load_doc_meta, quy_che_versions, vlm_doc_ids
    doc_meta = load_doc_meta()
    version_docs = set(quy_che_versions(doc_meta).values())
    vlm = vlm_doc_ids()
    for q in qs + oos:
        if any(e["doc_id"] in vlm for e in q.get("expected") or []) and "ctdt_vlm" not in q.get("flags", []):
            q.setdefault("flags", []).append("ctdt_vlm")
        if (q.get("user_ctx") or {}).get("khoa") and "phu_thuoc_khoa" not in q.get("flags", []):
            q.setdefault("flags", []).append("phu_thuoc_khoa")
    ctdt = [q for q in qs if q["doc_type"] == "ctdt"]
    print(f"{len(qs)} câu answer + {len(oos)} câu refuse (test); {n_clar} câu ask_clarify không chấm truy hồi; ctdt {len(ctdt)}")

    import copy as _copy
    from rag.embedding.qdrant_store import connect
    from rag.embedding.settings import embedding_config
    from rag.retrieval.dense import QueryEmbedder
    from rag.retrieval.reranker import make_reranker
    from rag.retrieval.retriever import Retriever
    from rag.retrieval.settings import retrieval_config
    ecfg, rcfg0 = embedding_config(), retrieval_config()
    rc = _copy.deepcopy(rcfg0)
    rc["n_rerank"] = 10
    rc["reranker"] = {**rc["reranker"], "backend": "onnx", "max_length": 256}
    rt = Retriever(ecfg, rc, client=connect(ecfg["qdrant"]["url"]), embedder=QueryEmbedder(ecfg), reranker=make_reranker(rc))
    ix = {c: E.ChunkIndex.load(ecfg["chunks"][c], ecfg["c3_parents"] if c == "c3" else None) for c in ("c1", "c2", "c3")}
    ix_text = {"c2_novlm": E.ChunkIndex.load(ecfg["chunks"]["c2_novlm"], None, with_content=True), "c2": E.ChunkIndex.load(ecfg["chunks"]["c2"], None, with_content=True)}

    ts = time.strftime("%Y%m%d-%H%M%S")
    out = ROOT / "data" / "eval" / "runs" / (f"{ts}_SMOKE" if a.smoke else f"{ts}_TEST")
    out.mkdir(parents=True)
    jobs = [(f"{c}", c, ix[c], "char", qs + oos, [m]) for c, m in GRID]
    jobs += [("c2_novlm(text)", "c2_novlm", ix_text["c2_novlm"], "text", ctdt, ["hybrid"]), ("c2(text)", "c2", ix_text["c2"], "text", ctdt, ["hybrid"])]
    total = sum(len(j[4]) * len(j[5]) for j in jobs)
    print(f"{total} lượt chạy -> {out}")
    n = 0
    t0 = time.time()
    with (out / "per_question.jsonl").open("w", encoding="utf-8") as f:
        for label, config, index, cov, qlist, mlist in jobs:
            for q in qlist:
                for mode in mlist:
                    n += 1
                    rec = E.run_cell(rt, label, config, mode, q, index, 0.5, cov, version_docs, doc_meta)
                    rec["tags"] = sorted(set(rec.get("tags", [])) | tags_of(q))
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    f.flush()
                    if n % 50 == 0:
                        print(f"  {n}/{total} ({time.time() - t0:.0f}s)", flush=True)

    per_q = [json.loads(line) for line in (out / "per_question.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    summ = E.aggregate(per_q)
    E.write_csv(out / "summary.csv", summ)
    S = lambda label, mode, kind="all", g="all": next((r for r in summ if r["label"] == label and r["mode"] == mode and r["kind"] == kind and r["group"] == g), None)  # noqa: E731
    f3 = E.fmt

    L = [f"# Kết quả truy hồi trên TEST — run `{out.name}`", "",
         "**Kết quả test chỉ dùng để báo cáo, không dùng để chọn hay chỉnh bất kỳ tham số nào.** Chạy một lần theo `docs/eval_plan_final.md`."]
    if a.rerun_reason:
        L += ["", f"> **Chạy lại vì lỗi hạ tầng** (không phải vì kết quả): {a.rerun_reason}. Lần trước: {', '.join(prev)}."]
    L += ["", "## Điều kiện chạy (đã kiểm trước khi chạy)", "",
          f"- Tập test: **{pre['test']['n']}** câu, sha256 `{pre['test']['sha256']}` — khớp TESTSET_FROZEN.md ({len(qs)} answer + {len(oos)} refuse được chấm; {n_clar} ask_clarify không chấm truy hồi).",
          f"- Index: FROZEN.md sha256 `{pre['index']['frozen_sha'][:16]}…` = FROZEN_2026-11-29d, khớp lần index gần nhất và file chunk trên đĩa.",
          f"- Kế hoạch: `docs/eval_plan_final.md` ở commit {pre['plan_commit']}; cấu hình chạy khớp kế hoạch: " + "; ".join(pre["config_checks"]) + ".",
          f"- Lưới: c1/c2/c3 × {{hybrid, bm25}}; c2 × hybrid_rerank (ONNX int8, n_rerank 10, max_length 256); c2_novlm so với c2 trên {len(ctdt)} câu ctdt (hybrid, chấm theo token). Span trúng khi HỢP chunk phủ ≥ 50% (docs/eval_metrics.md).",
          f"- Cổng từ chối: ngưỡng CỐ ĐỊNH dense < {TH_DENSE} HOẶC bm25 < {TH_BM25} (chốt trên dev), không tìm ngưỡng mới.", ""]

    def row(label, mode, g=("all", "all")):
        r = S(label, mode, *g)
        return r

    cols = ["label", "mode", "n", "recall@1", "recall@3", "recall@5", "recall@10", "mrr", "recall@budget", "latency_p50_s", "latency_p95_s"]
    main_rows = [S(l, m) for l, m in GRID] + [S("c2(text)", "hybrid"), S("c2_novlm(text)", "hybrid")]
    L += ["## 1. Tổng thể (toàn bộ câu answer của test)", ""] + E.md_table([r for r in main_rows if r], cols) + [""]

    # nhóm nguồn câu
    L += ["## 2. Theo nguồn câu: toàn bộ / LLM-sinh / human", ""]
    for lab, mode in (MAIN, ("c2", "hybrid_rerank")):
        rr = []
        for name, g in (("toàn bộ", ("all", "all")), ("LLM-sinh", ("tag", "llm")), ("human", ("tag", "human"))):
            r = S(lab, mode, *g)
            if r:
                rr.append({"nhóm": name, **{k: r[k] for k in ("n", "recall@1", "recall@3", "recall@5", "recall@10", "mrr", "recall@budget")}})
        L += [f"**{lab} / {mode}**", ""] + E.md_table(rr, ["nhóm", "n", "recall@1", "recall@3", "recall@5", "recall@10", "mrr", "recall@budget"]) + [""]
    rr = []
    for lab, mode in GRID:
        for name, g in (("LLM-sinh", ("tag", "llm")), ("human", ("tag", "human"))):
            r = S(lab, mode, *g)
            if r:
                rr.append({"cfg": f"{lab} / {mode}", "nhóm": name, **{k: r[k] for k in ("n", "recall@5", "mrr", "recall@budget")}})
    L += ["Mọi cấu hình, theo nguồn:", ""] + E.md_table(rr, ["cfg", "nhóm", "n", "recall@5", "mrr", "recall@budget"]) + [""]

    # doc_type
    dts = sorted({r["group"] for r in summ if r["kind"] == "doc_type" and r["label"] == "c2" and r["mode"] == "hybrid"})
    for metric in ("recall@5", "mrr", "recall@budget"):
        rr = []
        for lab, mode in GRID:
            rw = {"cfg": f"{lab} / {mode}"}
            for d in dts:
                r = S(lab, mode, "doc_type", d)
                rw[d] = f"{r[metric]:.3f} (n={r['n']})" if r and r[metric] is not None else "-"
            rr.append(rw)
        L += [f"## 3. {metric} theo doc_type", ""] + E.md_table(rr, ["cfg"] + dts) + [""]

    # phụ thuộc khóa
    rr = [S(l, m, "tag", "phu_thuoc_khoa") for l, m in GRID]
    L += ["## 4. Câu phụ thuộc khóa (có user_ctx.khoa)", ""] + E.md_table([r for r in rr if r], ["label", "mode", "n", "recall@1", "recall@5", "recall@10", "mrr", "recall@budget", "ver_ctx"],
                                                                         ["cấu hình", "chế độ", "n", "R@1", "R@5", "R@10", "MRR", "R@budget", "tỉ lệ chunk khớp khóa"]) + [""]
    vs = E.version_stats(per_q)
    if vs:
        L += ["Đúng phiên bản (câu phụ thuộc khóa có đáp án ở Quy chế):", "", "| cấu hình / chế độ | n | đúng phiên bản @5 | top-1 sai phiên bản |", "|---|---|---|---|"]
        L += [f"| {k} | {v['n']} | {f3(v['version_hit@5'])} | {f3(v['wrong_top1'])} |" for k, v in vs.items() if k.split(" / ")[0] in ("c1", "c2", "c3")]
        L.append("")

    # latency
    L += ["## 5. Độ trễ retrieve và rerank riêng (giây)", "", "retrieve = dense + sparse + fusion (không gồm embed, rerank, ghép context); rerank = chấm lại 10 ứng viên.", ""]
    L += E.md_table([r for r in main_rows[:7] if r], ["label", "mode", "n", "retrieve_p50_s", "retrieve_p95_s", "rerank_p50_s", "rerank_p95_s", "latency_p50_s", "latency_p95_s"],
                    ["cấu hình", "chế độ", "n", "retrieve p50", "retrieve p95", "rerank p50", "rerank p95", "tổng p50", "tổng p95"]) + [""]

    # bootstrap
    def vals(label, mode, metric, tag=None):
        return {r["id"]: r["metrics"][metric] for r in per_q if r["label"] == label and r["mode"] == mode and r.get("scored") and (tag is None or tag in r["tags"])}
    L += ["## 6. Khoảng tin cậy 95% (bootstrap 1000 lần, seed 42, theo câu)", "", "| cấu hình / chế độ | n | R@5 [95% CI] | MRR [95% CI] | R@budget [95% CI] |", "|---|---|---|---|---|"]
    for lab, mode in GRID:
        cells = []
        for m in METRICS3:
            v = list(vals(lab, mode, m).values())
            mu, lo, hi = boot_ci(v)
            cells.append(f"{mu:.3f} [{lo:.3f}; {hi:.3f}]")
        L.append(f"| {lab} / {mode} | {len(v)} | " + " | ".join(cells) + " |")
    L += ["", "Hiệu ghép cặp (cùng bộ câu, resample theo câu), chế độ hybrid:", "", "| hiệu | n | ΔR@5 [95% CI] | ΔMRR [95% CI] | ΔR@budget [95% CI] |", "|---|---|---|---|---|"]
    for other in ("c1", "c3"):
        cells = []
        for m in METRICS3:
            mu, lo, hi, k = boot_diff(vals("c2", "hybrid", m), vals(other, "hybrid", m))
            cells.append(f"{mu:+.3f} [{lo:+.3f}; {hi:+.3f}]")
        L.append(f"| c2 − {other} | {k} | " + " | ".join(cells) + " |")
    L.append("")

    # cổng từ chối
    def gate_rows(tag):
        sub = [r for r in per_q if tag is None or tag in r["tags"]]
        return E.combined_gate(sub, "c2", "hybrid", TH_DENSE, TH_BM25)
    L += ["## 7. Cổng từ chối (c2 / hybrid, ngưỡng cố định)", "", f"dense < {TH_DENSE} HOẶC bm25 < {TH_BM25}. refuse_correct = câu refuse bị chặn; refuse_wrong = câu answer bị chặn nhầm.", "",
          "| nhóm | cổng | n refuse | n answer | refuse_correct | refuse_wrong |", "|---|---|---|---|---|---|"]
    gate_out = {}
    for name, tag in (("toàn bộ", None), ("LLM-sinh", "llm"), ("human", "human")):
        for g in gate_rows(tag):
            L.append(f"| {name} | {g['gate']} | {g['n_neg']} | {g['n_pos']} | {f3(g['refuse_correct'])} ({g['n_correct']}/{g['n_neg']}) | {f3(g['refuse_wrong'])} ({g['n_wrong']}/{g['n_pos']}) |")
            gate_out[f"{name}/{g['gate']}"] = g
    L.append("")

    # lỗi
    qd = {q["id"]: q for q in qs}
    cell = [r for r in per_q if r["label"] == "c2" and r["mode"] == "hybrid" and r.get("scored")]
    errs = [r for r in sorted(cell, key=lambda r: r["id"]) if r["metrics"]["recall@10"] < 1.0]
    L += [f"## 8. Phân tích lỗi: câu answer trượt Recall@10 ở c2 / hybrid ({len(errs)}/{len(cell)} câu)", "", "Trượt = Recall@10 < 1. Top-3 doc = tài liệu của 3 chunk xếp đầu.", ""]
    for r in errs:
        q = qd[r["id"]]
        L += [f"- **{r['id']}** ({'human' if 'human' in r['tags'] else 'LLM'}, {r['doc_type']}, recall@10={r['metrics']['recall@10']:.2f}): {q['question']}",
              f"  - doc vàng: {', '.join(sorted({e['doc_id'] for e in q['expected']}))}", f"  - top-3 doc: {', '.join(r['top_docs'][:3]) or '(rỗng)'}"]
    L.append("")
    (out / "summary.md").write_text("\n".join(L), encoding="utf-8")
    (out / "config.json").write_text(json.dumps({"run": out.name, "split": "test", "preflight": pre, "rerun_reason": a.rerun_reason, "thresholds": {"dense": TH_DENSE, "bm25": TH_BM25},
                                                 "grid": GRID, "n_answer": len(qs), "n_refuse": len(oos), "n_ask_clarify_unscored": n_clar, "gate": gate_out,
                                                 "retrieval": {k: v for k, v in rcfg0.items() if k != "hf_cache_dir"}, "rerank": "onnx n_rerank=10 max_length=256"},
                                                ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Xong. {out / 'summary.md'}")


if __name__ == "__main__":
    main()
