"""Bộ chấm cho bộ riêng test2 (dev2 / test2): hành vi + truy hồi, chia theo nhom và source_tag.

- history: truyền cho pipeline (danh sách câu hỏi trước, cũ -> mới) nếu Pipeline.answer có tham số `history`; không có thì chỉ đưa câu hỏi.
  history_passed chỉ nói tham số đã được truyền; pipeline có viết lại hay không xem query_rewritten (v2.rewrite tắt thì không).
- Truy hồi chấm trên LOG của retriever, tức đúng truy vấn pipeline đã dùng (kể cả khi pipeline viết lại câu tiếp nối), không truy hồi lại
  bằng câu gốc. Câu pipeline chặn trước khi truy hồi thì không có log và không chấm truy hồi.
- Chỉ DÙNG LẠI rag.generation.e2e_eval (judge, number_recall, citation_hit, tổng hợp); không sửa tầng sinh.
Các hàm ở đây không tự tạo kết nối: retriever, llm, judge, chunk index do người gọi đưa vào (kiểm thử được bằng đồ giả).
"""
from __future__ import annotations

import copy
import inspect

from rag.evaluation import retrieval_eval as RE
from rag.evaluation import testset as T
from rag.evaluation.test2_set import NHOM
from rag.generation import e2e_eval as E
from rag.pipeline import Pipeline

METRICS = ("recall@1", "recall@3", "recall@5", "recall@10", "mrr", "recall@budget")


class RecordingRetriever:
    """Bọc retriever thật, ghi lại mọi lần retrieve (đây là log truy hồi dùng để chấm)."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.log: list[dict] = []

    def retrieve(self, query, *args, **kwargs):
        res = self.inner.retrieve(query, *args, **kwargs)
        self.log.append({"query": query, "res": res})
        return res

    def __getattr__(self, name):   # client, reranker, ... cho warmup
        return getattr(self.inner, name)


def build_pipeline(base_cfg: dict, over: dict, retriever, llm=None) -> tuple[Pipeline, dict]:
    """Pipeline theo một chế độ (E.MODES) + dict giữ Plan của câu gần nhất (để biết đúng mục context đã đưa vào prompt)."""
    cfg = copy.deepcopy(base_cfg)
    over = dict(over)
    if over.pop("_gate_dense", False):
        cfg["refusal"] = {**cfg["refusal"], "min_bm25": None}
    cfg.update(over)
    pipe = Pipeline(cfg, retriever=retriever, llm=llm)
    last: dict = {}
    orig = pipe.plan

    def plan(*a, **k):
        last["pl"] = orig(*a, **k)
        return last["pl"]

    pipe.plan = plan
    return pipe, last


def accepts_history(fn) -> bool:
    return "history" in inspect.signature(fn).parameters


def history_texts(q: dict) -> list[str]:
    """Dạng Pipeline nhận: các câu hỏi trước của người dùng, cũ -> mới."""
    return [h["content"] for h in q.get("history") or [] if h.get("role") == "user"]


def preprocess_flags(cfg: dict) -> dict:
    """Cờ v2 đổi truy vấn truy hồi (configs/v2.yaml); thiếu = tắt."""
    v2 = cfg.get("v2") or {}
    return {"rewrite": bool((v2.get("rewrite") or {}).get("enabled")), "normalize": (v2.get("normalize") or {}).get("mode", "b0"),
            "gate": (v2.get("gate") or {}).get("mode", "g0")}


def call_with_history(fn, q: dict) -> tuple[object, bool]:
    """Gọi fn(câu hỏi, user_ctx) kèm history nếu câu có lượt trước và fn nhận tham số đó. Trả (kết quả, đã truyền history)."""
    if history_texts(q) and accepts_history(fn):
        return fn(q["question"], q.get("user_ctx"), history=history_texts(q)), True
    return fn(q["question"], q.get("user_ctx")), False


def retrieval_record(q: dict, log: list[dict], ix, thr: float = 0.5) -> dict:
    """Bản ghi log truy hồi của một câu + chỉ số (chỉ câu mong đợi answer có span). Nhiều lần retrieve thì lấy lần cuối (lần sinh context)."""
    rec: dict = {"id": q["id"], "question": q["question"], "n_calls": len(log), "queries": [e["query"] for e in log],
                 "query_used": None, "query_rewritten": None, "ranked_ids": [], "context_ids": [], "metrics": None}
    if not log:
        return rec
    res = log[-1]["res"]
    ranked = [c["chunk_id"] for c in res.candidates.get("ranked", [])]
    items = res.context.get("items", [])
    rec.update(query_used=log[-1]["query"], query_rewritten=T.norm_text(log[-1]["query"]) != T.norm_text(q["question"]),
               ranked_ids=ranked[:20], context_ids=[it.get("id") for it in items])
    if E.expected_behavior(q) == "answer" and q.get("expected"):
        rec["metrics"] = RE.score_question(q, ranked, items, ix, thr)
    return rec


def judge_question(q: dict) -> str:
    """Câu tiếp nối: giám khảo cần thấy lượt trước mới hiểu câu hỏi."""
    prev = history_texts(q)
    return f"(Lượt trước: {prev[-1]}) {q['question']}" if prev else q["question"]


def tags(q: dict) -> dict:
    return {"nhom": q.get("nhom") or "", "source_tag": q.get("source_tag") or ""}


def evaluate_question(q: dict, mode: str, pipe, last: dict, recorder: RecordingRetriever, ix, judge=None) -> tuple[dict, dict]:
    """Chạy pipeline cho một câu. Trả (bản ghi hành vi/chất lượng, bản ghi log truy hồi)."""
    recorder.log.clear()
    last.clear()
    r, passed = call_with_history(pipe.answer, q)
    rr = {**retrieval_record(q, recorder.log, ix), "mode": mode, **tags(q), "history_passed": passed}
    exp, act = E.expected_behavior(q), E.actual_behavior(r.behavior)
    items = E.cited_items(last.get("pl"))
    rec = {"id": q["id"], "mode": mode, "question": q["question"], "history": q.get("history") or [], "history_passed": passed,
           "query_used": rr["query_used"], "user_ctx": q.get("user_ctx"), "expected": exp, "actual": act, "behavior": r.behavior,
           "reason": r.reason, "answer": r.answer, "timings": r.timings, "usage": r.usage, "number_recall": None, "citation_hit": None,
           "citation_coverage": None, "judge": None, "gold": q.get("answer_ref", ""), "spans": E.span_key(q), "ctx": E.compact_ctx(items), **tags(q)}
    if act == "answer":
        cov = r.checks.get("citation_coverage")
        rec["citation_coverage"] = cov.get("coverage") if isinstance(cov, dict) else cov
        if exp == "answer":
            rec["number_recall"] = E.number_recall(q.get("answer_ref", ""), r.answer)
            rec["citation_hit"] = E.citation_hit(r.answer, items, q.get("expected") or [], ix)
            if judge is not None:
                rec["judge"] = judge.score(judge_question(q), q.get("answer_ref", ""), r.answer)
    return rec, rr


def retrieve_only(q: dict, pipe, recorder: RecordingRetriever, ix) -> dict:
    """Chỉ truy hồi (pipe.plan, không gọi LLM). Câu có history mà pipeline chỉ hỗ trợ history ở answer() thì không chấm kiểu này."""
    recorder.log.clear()
    passed = False
    if q.get("history") and accepts_history(pipe.answer) and not accepts_history(pipe.plan):
        skip = "pipeline xử lý history trong answer(): phải chạy đầy đủ mới có truy vấn viết lại"
    else:
        _, passed = call_with_history(pipe.plan, q)
        skip = None
    return {**retrieval_record(q, recorder.log, ix), "mode": "retrieval_only", **tags(q), "history_passed": passed, "skipped": skip}


# ------------------------------------------------------------------ tổng hợp
def groups(recs: list[dict]) -> list[tuple[str, list[dict]]]:
    out = [("toàn bộ", recs)]
    seen = {r["nhom"] for r in recs}
    out += [(f"nhom={g}", [r for r in recs if r["nhom"] == g]) for g in [*NHOM, *sorted(seen - set(NHOM))] if g in seen]
    out += [(f"source_tag={t}", [r for r in recs if r["source_tag"] == t]) for t in sorted({r["source_tag"] for r in recs})]
    return out


def retrieval_means(recs: list[dict]) -> dict:
    scored = [r["metrics"] for r in recs if r.get("metrics")]
    return {"n": len(scored), **{m: E.mean([x[m] for x in scored]) for m in METRICS}}


def confounded(recs: list[dict]) -> list[str]:
    """source_tag trùng khít một nhom thì không tách được ảnh hưởng của người viết khỏi ảnh hưởng của nhóm: phải nói ra trong báo cáo."""
    notes = []
    for t in sorted({r["source_tag"] for r in recs}):
        ids = {r["id"] for r in recs if r["source_tag"] == t}
        for g in sorted({r["nhom"] for r in recs}):
            if ids == {r["id"] for r in recs if r["nhom"] == g}:
                notes.append(f"Mọi câu source_tag={t} chính là nhom={g}: hai cách chia này không tách được ảnh hưởng của nhau.")
    return notes


def summary_md(meta: dict, per_q: dict[str, list[dict]], retr: list[dict]) -> str:
    """per_q: {chế độ: bản ghi hành vi} (rỗng khi chỉ chạy truy hồi); retr: bản ghi log truy hồi của MỘT chế độ."""
    f3 = E.f3
    L = [f"# Đánh giá bộ test2 — tập {meta['split']} — run `{meta['run']}`", "",
         f"- {meta['n']} câu, sha256 `{meta['sha256'][:16]}…` (khớp TEST2_FROZEN.md)",
         f"- history: pipeline {'nhận' if meta['history_supported'] else 'KHÔNG nhận'} tham số history"
         + ("" if meta["history_supported"] else "; câu tiếp nối chỉ đưa câu hỏi, truy vấn truy hồi chính là câu tiếp nối"),
         "- Truy hồi chấm trên log retriever (truy vấn pipeline thực dùng); chỉ câu mong đợi answer có span.",
         "- Số câu mỗi nhóm nhỏ: đọc kèm n, không suy diễn thống kê."]
    if meta["split"] == "test2":
        L.append("- Kết quả test2 chỉ để báo cáo, KHÔNG dùng để chọn hay chỉnh tham số.")
    if meta.get("v2"):
        L.append(f"- Cờ v2: {meta['v2']}")
    L += [f"- {x}" for x in meta.get("notes", [])]
    L += [f"- {x}" for x in confounded(next(iter(per_q.values()), retr))]
    if per_q:
        L += ["", "## 1. Hành vi và chất lượng trả lời", "",
              "| nhóm | chế độ | n | accuracy | accuracy [95% CI] | refuse_correct (n) | refuse_wrong (n) | answer bị hỏi lại | judge TB (n) | number_recall | citation_hit |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
        names = [g for g, _ in groups(next(iter(per_q.values())))]
        for name in names:
            for mode, recs in per_q.items():
                sub = dict(groups(recs))[name]
                s = E.summarize_mode(sub)
                c = s["confusion"]
                ci = E.fmt_ci(E.ci_values(sub)["accuracy"])   # bootstrap 1000 lần, seed 42
                L.append(f"| {name} | {mode} | {c['n']} | {f3(c['accuracy'])} | {ci} | {f3(c['refuse_correct'])} ({c['n_expected_refuse']}) | "
                         f"{f3(c['refuse_wrong'])} ({c['n_expected_answer']}) | {f3(c['answer_asked_back'])} | {f3(s['judge_mean'])} ({s['judge_n']}) | "
                         f"{f3(s['number_recall'])} | {f3(s['citation_hit'])} |")
        for mode, recs in per_q.items():
            m = E.confusion([(r["expected"], r["actual"]) for r in recs])["matrix"]
            L += ["", f"Ma trận nhầm lẫn — {mode} (hàng = mong đợi)", "", "| mong đợi \\ thực tế | answer | refuse | ask_clarify |", "|---|---|---|---|"]
            L += [f"| {e} | {m[e]['answer']} | {m[e]['refuse']} | {m[e]['ask_clarify']} |" for e in E.BEHAVIORS]
    L += ["", "## 2. Truy hồi", "", "| nhóm | n chấm | " + " | ".join(METRICS) + " |", "|---|---|" + "---|" * len(METRICS)]
    for name, sub in groups(retr):
        s = retrieval_means(sub)
        L.append(f"| {name} | {s['n']} | " + " | ".join(f3(s[m]) for m in METRICS) + " |")
    follow = [r for r in retr if r["nhom"] == "tiep_noi"]
    if follow:
        L += ["", "## 3. Câu tiếp nối: truy vấn thực dùng", "", "| id | câu hỏi | history truyền | truy vấn truy hồi | viết lại | recall@budget |",
              "|---|---|---|---|---|---|"]
        for r in follow:
            used = r.get("query_used") or r.get("skipped") or "(không truy hồi)"
            L.append(f"| {r['id']} | {E.snip(r['question'], 80)} | {'có' if r['history_passed'] else 'không'} | {E.snip(used, 100).replace('|', '/')} | "
                     f"{ {True: 'có', False: 'không', None: '—'}[r.get('query_rewritten')]} | {f3((r.get('metrics') or {}).get('recall@budget'))} |")
    for mode, recs in per_q.items():
        bad = [r for r in recs if r["expected"] != r["actual"] or (r.get("judge") and r["judge"]["diem"] == 0)]
        L += ["", f"## 4. Câu sai hành vi hoặc judge = 0 — {mode} ({len(bad)})", "",
              "| id | nhom | câu hỏi | mong đợi → thực tế (lý do) | judge |", "|---|---|---|---|---|"]
        L += [f"| {r['id']} | {r['nhom']} | {E.snip(r['question'], 90).replace('|', '/')} | {r['expected']} → {r['actual']} ({r['reason'] or '-'}) | "
              f"{r['judge']['diem'] if r.get('judge') else '—'} |" for r in bad]
    return "\n".join(L) + "\n"
