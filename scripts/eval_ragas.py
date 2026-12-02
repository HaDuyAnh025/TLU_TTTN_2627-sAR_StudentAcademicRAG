"""Chạy riêng RAGAS trên câu trả lời TEST đã lưu của hệ thống chính (không sinh lại; chỉ báo cáo, không chỉnh tham số hệ thống).

    python scripts/eval_ragas.py --main-run data/eval/runs/20261130-085328_e2e_TEST          # kiểm cổng + ước tính chi phí
    python scripts/eval_ragas.py --main-run ... --yes                                         # chạy thật -> data/eval/runs/<ts>_ragas/

Cấu hình chạy (sửa lỗi hạ tầng của lần post-hoc đầu): RunConfig timeout 180 s, max_workers 2, max_retries 5; answer_relevancy strictness 3
với bypass_n=True (mỗi lần sinh là một lời gọi riêng, vì gpt-4o-mini qua langchain không luôn trả n=3); câu thiếu điểm được chấm lại tối đa 2 vòng.
Cần: pip install -r requirements-eval.txt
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

from rag.generation import e2e_eval as E  # noqa: E402
from rag.generation.llm import llm_config  # noqa: E402

import eval_e2e as EE  # noqa: E402

COST_CAP = 1.0
METRICS = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
EMB_MODEL = "text-embedding-3-small"
EMB_PRICE = 0.02  # USD / 1M token (chỉ để ước tính, không đếm được qua callback)


def build_samples(qs, main_recs):
    samples, ids = [], []
    for q in qs:
        r = main_recs[q["id"]]
        if r["expected"] == "answer" and r["actual"] == "answer":
            samples.append({"user_input": q["question"], "response": r["answer"].split("Nguồn:")[0].strip(),
                            "retrieved_contexts": [c["text"] for c in r["ctx"]], "reference": q.get("answer_ref", "")})
            ids.append(q["id"])
    return samples, ids


def evaluate_rows(samples, cfg):
    """Chấm một danh sách mẫu; trả (DataFrame, input_tokens, output_tokens)."""
    from langchain_openai import ChatOpenAI, OpenAIEmbeddings
    from ragas import EvaluationDataset, evaluate
    from ragas.cost import get_token_usage_for_openai
    from ragas.embeddings import LangchainEmbeddingsWrapper
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import AnswerRelevancy, ContextPrecision, ContextRecall, Faithfulness
    from ragas.run_config import RunConfig
    from rag.ingestion.vlm_ocr import _load_env
    _load_env()   # nạp OPENAI_API_KEY từ .env (không in khóa)
    llm = LangchainLLMWrapper(ChatOpenAI(model=cfg["model"], temperature=0, max_retries=5, timeout=120), bypass_n=True)
    emb = LangchainEmbeddingsWrapper(OpenAIEmbeddings(model=EMB_MODEL))
    res = evaluate(EvaluationDataset.from_list(samples), metrics=[Faithfulness(), AnswerRelevancy(strictness=3), ContextPrecision(), ContextRecall()],
                   llm=llm, embeddings=emb, run_config=RunConfig(timeout=180, max_workers=2, max_retries=5), token_usage_parser=get_token_usage_for_openai,
                   raise_exceptions=False, show_progress=False)
    u = res.total_tokens()
    return res.to_pandas(), int(u.input_tokens), int(u.output_tokens)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--main-run", required=True)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--rounds", type=int, default=3, help="số vòng chấm (vòng 2+ chỉ chấm lại câu còn thiếu điểm)")
    a = ap.parse_args()
    rows, meta = EE.test_gates()
    ids_all = set(meta["test"]["ids"])
    qs = sorted((r for r in rows if r["id"] in ids_all), key=lambda r: r["id"])
    gm = {q["id"]: E.group_of(q) for q in qs}
    run_dir = Path(a.main_run)
    main_recs = {r["id"]: r for r in map(json.loads, (run_dir / "per_question.jsonl").read_text(encoding="utf-8").splitlines()) if r["mode"] == "v5_fuzzy"}
    assert set(main_recs) == ids_all
    samples, ids = build_samples(qs, main_recs)
    cfg = llm_config()
    est = len(samples) * (16000 / 1e6 * cfg["price_per_1m_tokens"]["input"] + 4000 / 1e6 * cfg["price_per_1m_tokens"]["output"]) * 1.3 + len(samples) * 4 * 300 / 1e6 * EMB_PRICE
    print(f"Cổng đạt. {len(samples)} câu x 4 chỉ số (answer_relevancy strictness 3); ước tính vòng 1 ≈ {est:.3f} USD (các vòng sau chỉ chấm câu thiếu); trần {COST_CAP} USD")
    if est > COST_CAP:
        raise SystemExit("Dừng: ước tính vượt trần")
    if not a.yes:
        print("Chưa gọi API. Thêm --yes.")
        return
    import pandas as pd
    import ragas
    out_dir = ROOT / "data" / "eval" / "runs" / (time.strftime("%Y%m%d-%H%M%S") + "_ragas")
    out_dir.mkdir(parents=True, exist_ok=True)
    full = pd.DataFrame({"id": ids, **{m: float("nan") for m in METRICS}}).set_index("id")
    tin = tout = 0
    rounds_log = []
    for rd in range(1, a.rounds + 1):
        todo = [i for i in ids if full.loc[i, list(METRICS)].isna().any()]
        if not todo:
            break
        idx = [ids.index(i) for i in todo]
        df, ti, to = evaluate_rows([samples[j] for j in idx], cfg)
        tin, tout = tin + ti, tout + to
        for i, (_, row) in zip(todo, df.iterrows()):
            for m in METRICS:
                if m in df.columns and row[m] == row[m] and full.loc[i, m] != full.loc[i, m]:
                    full.loc[i, m] = float(row[m])
        miss = {m: int(full[m].isna().sum()) for m in METRICS}
        cost = tin / 1e6 * cfg["price_per_1m_tokens"]["input"] + tout / 1e6 * cfg["price_per_1m_tokens"]["output"]
        rounds_log.append({"round": rd, "n_rows": len(todo), "missing_after": miss, "cost_usd": round(cost, 4)})
        print(f"vòng {rd}: chấm {len(todo)} câu; thiếu điểm còn lại {miss}; chi phí LLM tích lũy {cost:.4f} USD", flush=True)
        if cost > COST_CAP:
            raise SystemExit(f"Dừng: chi phí vượt {COST_CAP} USD")
    full.reset_index().to_csv(out_dir / "ragas_per_question.csv", index=False, encoding="utf-8")
    cost_llm = tin / 1e6 * cfg["price_per_1m_tokens"]["input"] + tout / 1e6 * cfg["price_per_1m_tokens"]["output"]
    L = [f"# RAGAS trên TEST (chấm riêng, chỉ báo cáo) — run `{out_dir.name}`", "",
         f"- Tập test {meta['test']['n']} câu, sha256 `{meta['test']['sha256'][:16]}…`; câu trả lời và context lấy từ run `{run_dir.name}` (v5_fuzzy, cổng OR), KHÔNG sinh lại; "
         f"chấm {len(ids)} câu mong đợi answer và được trả lời; ground truth = đáp án vàng; response = phần nội dung bỏ mục Nguồn",
         f"- RAGAS {ragas.__version__}; LLM chấm: {cfg['model']} (temperature 0); embedding: {EMB_MODEL}",
         "- Cấu hình chạy: RunConfig timeout 180 s, max_workers 2, max_retries 5; answer_relevancy strictness 3 với bypass_n=True (mỗi lần sinh là một lời gọi riêng); "
         f"câu thiếu điểm chấm lại tối đa {a.rounds} vòng",
         f"- Chi phí: LLM chấm {tin} token vào + {tout} token ra (đếm qua token_usage_parser của RAGAS) = **{cost_llm:.4f} USD**; embedding không đếm được qua callback "
         f"(ước tính {len(ids) * 4 * 300 / 1e6 * EMB_PRICE:.5f} USD)", "",
         "| vòng | số câu chấm | thiếu điểm sau vòng (faithfulness / answer_relevancy / context_precision / context_recall) | chi phí LLM tích lũy |", "|---|---|---|---|"]
    for r in rounds_log:
        L.append(f"| {r['round']} | {r['n_rows']} | {' / '.join(str(r['missing_after'][m]) for m in METRICS)} | {r['cost_usd']} USD |")
    L += ["", "| nhóm | n | " + " | ".join(METRICS) + " |", "|---|---|" + "---|" * len(METRICS)]
    for g, k in {"toàn bộ": None, "LLM-sinh": "llm", "human": "human"}.items():
        sub = full[[(gm[i] == k) if k else True for i in full.index]]
        L.append(f"| {g} | {len(sub)} | " + " | ".join(f"{sub[m].mean():.3f} (n={int(sub[m].notna().sum())})" for m in METRICS) + " |")
    miss_final = {m: int(full[m].isna().sum()) for m in METRICS}
    L += ["", f"Số câu còn thiếu điểm sau {len(rounds_log)} vòng: " + (", ".join(f"{m} {n}" for m, n in miss_final.items()) if any(miss_final.values()) else "không (đủ điểm cho cả "
          f"{len(ids)} câu ở mọi chỉ số)")]
    (out_dir / "summary.md").write_text("\n".join(L), encoding="utf-8")
    print(f"Xong {out_dir}; chi phí LLM {cost_llm:.4f} USD; thiếu {miss_final}")


if __name__ == "__main__":
    main()
