"""Đánh giá post-hoc trên TEST (chỉ báo cáo, không chỉnh tham số): (1) baseline không RAG, (2) RAGAS trên câu trả lời đã lưu của hệ thống chính.

    python scripts/eval_posthoc.py --main-run data/eval/runs/20261130-085328_e2e_TEST          # kiểm cổng + dry-run chi phí
    python scripts/eval_posthoc.py --main-run ... --yes                                         # chạy thật -> data/eval/runs/<ts>_posthoc/summary.md
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from rag.evaluation import testset as T  # noqa: E402
from rag.generation import e2e_eval as E  # noqa: E402
from rag.generation.llm import OpenAILLM, llm_config  # noqa: E402

import eval_e2e as EE  # noqa: E402

COST_CAP = 1.0
BASE_SYSTEM = "Bạn là trợ lý trả lời câu hỏi học vụ của Trường Đại học Thăng Long. Nếu không biết thì nói không biết."
IDK = ("không biết", "không có thông tin", "không thể cung cấp", "không đủ thông tin", "không tìm thấy", "chưa có thông tin", "không rõ", "không có dữ liệu",
       "tôi không thể trả lời", "xin lỗi")


def is_idk(text: str) -> bool:
    low = " ".join((text or "").lower().split())
    return any(m in low[:300] for m in IDK) and len(low) < 700 or low.startswith(("tôi không biết", "mình không biết"))


def gates():
    rows, meta = EE.test_gates()
    return rows, meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--main-run", required=True)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--skip-ragas", action="store_true")
    a = ap.parse_args()
    run_dir = Path(a.main_run)
    rows, meta = gates()
    ids = set(meta["test"]["ids"])
    qs = sorted((r for r in rows if r["id"] in ids), key=lambda r: r["id"])
    gm = {q["id"]: E.group_of(q) for q in qs}
    main_recs = {r["id"]: r for r in map(json.loads, (run_dir / "per_question.jsonl").read_text(encoding="utf-8").splitlines()) if r["mode"] == "v5_fuzzy"}
    assert set(main_recs) == ids, "run chính không đủ 120 câu v5_fuzzy"
    n_ans = sum(1 for q in qs if E.expected_behavior(q) == "answer")
    n_rag = sum(1 for r in main_recs.values() if r["actual"] == "answer" and r["expected"] == "answer")
    est = 120 * (350 / 1e6 * 0.15 + 350 / 1e6 * 0.6) + n_ans * (500 / 1e6 * E.JUDGE_PRICE["input"] + 450 / 1e6 * E.JUDGE_PRICE["output"]) \
        + (0 if a.skip_ragas else n_rag * (16000 / 1e6 * 0.15 + 4000 / 1e6 * 0.6))
    print(f"Cổng đạt (TESTSET_FROZEN, FROZEN d, kế hoạch). Dry-run: baseline 120 câu + judge {n_ans} câu + RAGAS {0 if a.skip_ragas else n_rag} câu x 4 chỉ số; ước tính cận trên {est:.3f} USD (trần {COST_CAP})")
    if est > COST_CAP:
        raise SystemExit("Dừng: ước tính vượt trần")
    if not a.yes:
        print("Chưa gọi API. Thêm --yes.")
        return

    cfg = llm_config()
    llm = OpenAILLM(cfg)
    judge = E.Judge(llm._get_client, ROOT / "data" / "processed" / "llm_usage.jsonl")
    out_dir = ROOT / "data" / "eval" / "runs" / (time.strftime("%Y%m%d-%H%M%S") + "_posthoc")
    out_dir.mkdir(parents=True, exist_ok=True)

    # ---- 1. baseline không RAG
    base = []
    cost_b = 0.0
    for i, q in enumerate(qs, 1):
        r = llm.chat([{"role": "system", "content": BASE_SYSTEM}, {"role": "user", "content": q["question"]}], "baseline_no_rag")
        exp = E.expected_behavior(q)
        idk = is_idk(r.text)
        rec = {"id": q["id"], "group": gm[q["id"]], "expected": exp, "question": q["question"], "answer": r.text, "idk": idk, "number_recall": None, "judge": None,
               "usage": {"input_tokens": r.input_tokens, "output_tokens": r.output_tokens, "seconds": r.seconds}}
        if exp == "answer":
            rec["number_recall"] = E.number_recall(q.get("answer_ref", ""), r.text)
            rec["judge"] = judge.score(q["question"], q.get("answer_ref", ""), r.text)
        cost_b += (r.input_tokens * cfg["price_per_1m_tokens"]["input"] + r.output_tokens * cfg["price_per_1m_tokens"]["output"]) / 1e6
        base.append(rec)
        if i % 20 == 0:
            print(f"  baseline {i}/120", flush=True)
    (out_dir / "baseline_per_question.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in base), encoding="utf-8")

    def stats(recs_base, recs_main):
        ans_b = [r for r in recs_base if r["expected"] == "answer"]
        ref_b = [r for r in recs_base if r["expected"] == "refuse"]
        j = lambda rs: [r["judge"]["diem"] for r in rs if r.get("judge") and r["judge"]["diem"] is not None]
        mean = E.mean
        ans_m = [r for r in recs_main if r["expected"] == "answer"]
        ref_m = [r for r in recs_main if r["expected"] == "refuse"]
        jm = [r["judge"]["diem"] for r in ans_m if r.get("judge") and r["judge"]["diem"] is not None]
        return {
            "n_answer": len(ans_b), "n_refuse": len(ref_b),
            "judge_all": (sum(j(ans_b)) / len(ans_b)) if ans_b else None, "judge_all_main": (sum(jm) / len(ans_m)) if ans_m else None,
            "judge_answered": mean(j([r for r in ans_b if not r["idk"]])), "n_answered_b": sum(1 for r in ans_b if not r["idk"]),
            "judge_dist_b": {k: j(ans_b).count(k) for k in (0, 1, 2)}, "judge_dist_m": {k: jm.count(k) for k in (0, 1, 2)},
            "nr_b": mean([r["number_recall"] for r in ans_b]), "nr_m": mean([r["number_recall"] for r in ans_m if r["actual"] == "answer"]),
            "nr_b_answered": mean([r["number_recall"] for r in ans_b if not r["idk"]]),
            "idk_answer_b": sum(r["idk"] for r in ans_b) / len(ans_b) if ans_b else None,
            "idk_refuse_b": sum(r["idk"] for r in ref_b) / len(ref_b) if ref_b else None,
            "idk_answer_m": sum(1 for r in ans_m if r["actual"] != "answer") / len(ans_m) if ans_m else None,
            "idk_refuse_m": sum(1 for r in ref_m if r["actual"] != "answer") / len(ref_m) if ref_m else None,
            "judge_main_answered": mean(jm), "n_answered_m": len(jm),
            "ci_b": E.bootstrap_ci([float(x) for x in j(ans_b)]), "ci_m": E.bootstrap_ci([float(r["judge"]["diem"]) if r.get("judge") and r["judge"]["diem"] is not None else 0.0 for r in ans_m]),
        }

    main_list = [main_recs[q["id"]] for q in qs]
    groups = {"toàn bộ": None, "LLM-sinh": "llm", "human": "human"}
    S = {g: stats([r for r in base if k is None or r["group"] == k], [r for r in main_list if k is None or gm[r["id"]] == k]) for g, k in groups.items()}

    # ---- 2. RAGAS
    ragas_md, ragas_cost = [], 0.0
    if not a.skip_ragas:
        ragas_md, ragas_cost = run_ragas(qs, main_recs, gm, out_dir, cfg)

    md = render(meta, run_dir.name, S, base, main_list, ragas_md, cost_b, judge.cost(), ragas_cost, cfg)
    (out_dir / "summary.md").write_text(md, encoding="utf-8")
    print(f"Xong {out_dir}; baseline {cost_b:.4f} + judge {judge.cost():.4f} + RAGAS {ragas_cost:.4f} USD")


def run_ragas(qs, main_recs, gm, out_dir, cfg):
    import ragas
    from langchain_openai import ChatOpenAI, OpenAIEmbeddings
    from ragas import EvaluationDataset, evaluate
    from ragas.embeddings import LangchainEmbeddingsWrapper
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness
    from rag.ingestion.vlm_ocr import _load_env
    _load_env()
    llm_name, emb_name = cfg["model"], "text-embedding-3-small"
    samples, ids = [], []
    for q in qs:
        r = main_recs[q["id"]]
        if r["expected"] == "answer" and r["actual"] == "answer":
            answer = r["answer"]
            body = answer.split("Nguồn:")[0].strip()
            samples.append({"user_input": q["question"], "response": body, "retrieved_contexts": [c["text"] for c in r["ctx"]], "reference": q.get("answer_ref", "")})
            ids.append(q["id"])
    ds = EvaluationDataset.from_list(samples)
    res = evaluate(ds, metrics=[Faithfulness(), AnswerRelevancy(), ContextPrecision(), ContextRecall()],
                   llm=LangchainLLMWrapper(ChatOpenAI(model=llm_name, temperature=0)), embeddings=LangchainEmbeddingsWrapper(OpenAIEmbeddings(model=emb_name)),
                   raise_exceptions=False, show_progress=False)
    df = res.to_pandas()
    cols = [c for c in ("faithfulness", "answer_relevancy", "context_precision", "context_recall") if c in df.columns]
    df.insert(0, "id", ids)
    df.to_csv(out_dir / "ragas_per_question.csv", index=False, encoding="utf-8")
    try:
        usage = res.total_tokens()
        cost = usage.input_tokens / 1e6 * cfg["price_per_1m_tokens"]["input"] + usage.output_tokens / 1e6 * cfg["price_per_1m_tokens"]["output"]
    except Exception:  # noqa: BLE001
        cost = 0.0
    md = [f"RAGAS {ragas.__version__}; LLM chấm: {llm_name} (temperature 0); embedding: {emb_name}; chấm {len(ids)} câu hệ thống chính được trả lời (không sinh lại); "
          "ground truth = đáp án vàng; contexts = các mục context đã đưa vào prompt (từ per_question của run chính); response = phần nội dung bỏ mục Nguồn.", "",
          "| nhóm | n | " + " | ".join(cols) + " |", "|---|---|" + "---|" * len(cols)]
    dfx = df.set_index("id")
    for g, k in {"toàn bộ": None, "LLM-sinh": "llm", "human": "human"}.items():
        sub = dfx[[gm[i] == k if k else True for i in dfx.index]]
        md.append(f"| {g} | {len(sub)} | " + " | ".join(f"{sub[c].mean():.3f} (n={int(sub[c].notna().sum())})" if len(sub) else "—" for c in cols) + " |")
    md += ["", "(NaN do lỗi chấm được bỏ khỏi trung bình; n là số câu có điểm.)"]
    return md, cost


def f(v, nd=3):
    return "—" if v is None else f"{v:.{nd}f}"


def render(meta, main_name, S, base, main_list, ragas_md, cost_b, cost_j, cost_r, cfg) -> str:
    L = [f"# Đánh giá post-hoc trên TEST (chỉ báo cáo, không chỉnh tham số)", "",
         f"- Tập test: {meta['test']['n']} câu, sha256 `{meta['test']['sha256'][:16]}…` (khớp TESTSET_FROZEN.md); index FROZEN (d) sha `{meta['frozen_md_sha'][:16]}…`",
         f"- Hệ thống chính: run `{main_name}`, chế độ v5_fuzzy, cổng OR, prompt v4",
         f"- Baseline không RAG: {cfg['model']}, temperature 0, system prompt: \"{BASE_SYSTEM}\", không context; judge {E.JUDGE_MODEL} cùng prompt (sha256 `{E.judge_sha256()[:16]}…`)",
         f"- \"Không biết\" = câu trả lời chứa cụm từ từ chối ({', '.join(IDK[:6])}…) và ngắn (< 700 ký tự); với hệ thống chính = refuse hoặc ask_clarify",
         f"- Chi phí: baseline {cost_b:.4f} + judge {cost_j:.4f} + RAGAS {cost_r:.4f} = **{cost_b + cost_j + cost_r:.4f} USD**", "",
         "## 1. Baseline không RAG so với hệ thống chính", ""]
    for g, s in S.items():
        L += [f"### Nhóm {g} ({s['n_answer']} câu answer, {s['n_refuse']} câu refuse)", "",
              "| chỉ số | baseline không RAG | hệ thống chính (RAG) |", "|---|---|---|",
              f"| judge TB trên mọi câu answer (từ chối tính 0) | {f(s['judge_all'])} | {f(s['judge_all_main'])} |",
              f"| judge TB chỉ trên câu được trả lời | {f(s['judge_answered'])} (n={s['n_answered_b']}) | {f(s['judge_main_answered'])} (n={s['n_answered_m']}) |",
              f"| phân bố judge 0/1/2 (mọi câu answer) | {s['judge_dist_b']} | {s['judge_dist_m']} (+ câu bị từ chối) |",
              f"| number_recall (câu có số; từ chối = 0 cho baseline, bỏ cho RAG) | {f(s['nr_b'])} | {f(s['nr_m'])} |",
              f"| \"không biết\" trên câu answer | {f(s['idk_answer_b'])} | {f(s['idk_answer_m'])} |",
              f"| \"không biết\" trên câu refuse (càng cao càng tốt) | {f(s['idk_refuse_b'])} | {f(s['idk_refuse_m'])} |", ""]
    s = S["toàn bộ"]
    ci = lambda c: "—" if not c else f"{c[0]:.3f} [{c[1]:.3f}; {c[2]:.3f}]"
    L += ["Bootstrap 95% (1000, seed 42) của judge TB trên mọi câu answer (từ chối tính 0): "
          f"baseline {ci(s['ci_b'])}; hệ thống chính {ci(s['ci_m'])}.", ""]
    L += ["## 2. RAGAS", ""] + (ragas_md or ["(bỏ qua)"]) + [""]
    L += ["## 3. Câu baseline trả lời sai nhưng RAG đúng (judge baseline 0, RAG 2): vài ví dụ", ""]
    mm = {r["id"]: r for r in main_list}
    ex = [b for b in base if b["judge"] and b["judge"]["diem"] == 0 and mm[b["id"]].get("judge") and mm[b["id"]]["judge"]["diem"] == 2][:5]
    for b in ex:
        L.append(f"- {b['id']}: {' '.join(b['question'].split())[:110]} → baseline: {' '.join(b['answer'].split())[:140]}")
    return "\n".join(L)


if __name__ == "__main__":
    main()
