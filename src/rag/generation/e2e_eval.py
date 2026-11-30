"""Đánh giá end-to-end tầng trả lời trên DEV: hành vi, độ đúng số liệu, LLM-judge, trích dẫn, latency, token, chi phí.

Chỉ ĐỌC data/eval/questions.jsonl. Không gọi mạng ở các hàm thuần (number_recall, confusion, citation_hit, thống kê) để kiểm thử được.
Quy ước:
  - hành vi mong đợi: answer | refuse | ask_clarify (ask_clarify_or_multi_version -> ask_clarify); hành vi thực tế multi_version tính là ask_clarify.
  - number_recall: tập số (đã chuẩn hóa 650.000 = 650000, 4,0 = 4) trong answer_ref có trong câu trả lời; câu không có số trong đáp án vàng bị bỏ khỏi trung bình.
  - citation_hit: câu trả lời có ít nhất 1 [k] sao cho HỢP các mục context được trích dẫn (cùng doc_id) phủ >= 50% ký tự của ít nhất một span vàng.
  - judge: gpt-5.4-mini, 0/1/2, chỉ chấm câu thực tế được trả lời (behavior = answer); câu answer bị từ chối/hỏi lại tính riêng ở refuse_wrong.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from rag.evaluation import testset as T
from rag.generation import guardrails as G

BEHAVIORS = ("answer", "refuse", "ask_clarify")
MODES = {
    "v4_text": {"version_decision": "v4_text"},
    "v5_exact": {"version_decision": "v5_json_quote", "version_decision_quote_match": "exact"},
    "v5_fuzzy": {"version_decision": "v5_json_quote", "version_decision_quote_match": "fuzzy"},
    "v5_fuzzy_dense": {"version_decision": "v5_json_quote", "version_decision_quote_match": "fuzzy", "_gate_dense": True},  # cổng chỉ dense (min_bm25 = null)
}
DEFAULT_MODES = ["v4_text", "v5_exact", "v5_fuzzy"]
TEST_MODES = ["v5_fuzzy", "v4_text", "v5_exact", "v5_fuzzy_dense"]   # v5_fuzzy + cổng OR = hệ thống chính; còn lại là ablation (docs/eval_plan_final.md mục 2)

JUDGE_MODEL = "gpt-5.4-mini"
JUDGE_SYSTEM = (
    "Bạn là giám khảo chấm câu trả lời của trợ lý tra cứu học vụ so với ĐÁP ÁN VÀNG. Chỉ so với đáp án vàng, không dùng kiến thức bên ngoài.\n"
    "Thang điểm:\n"
    "2 = đúng đủ: có đầy đủ các ý và số liệu chính của đáp án vàng, không mâu thuẫn với đáp án vàng.\n"
    "1 = đúng một phần: đúng một số ý/số liệu chính nhưng thiếu ý quan trọng, hoặc sai một số liệu phụ.\n"
    "0 = sai: mâu thuẫn với đáp án vàng, sai số liệu chính, hoặc không trả lời được ý chính của câu hỏi.\n"
    "Không trừ điểm vì định dạng, trích dẫn [k], mục Nguồn, hoặc vì câu trả lời có thêm thông tin không mâu thuẫn với đáp án vàng.\n"
    'Chỉ trả về JSON: {"diem": 0|1|2, "ly_do": "một câu ngắn"}.'
)
JUDGE_USER = "Câu hỏi: {question}\n\nĐÁP ÁN VÀNG:\n{gold}\n\nCÂU TRẢ LỜI CỦA TRỢ LÝ:\n{answer}"
JUDGE_PRICE = {"input": 0.75, "output": 4.50}  # gpt-5.4-mini, USD/1M token (configs/testset.yaml)


def judge_sha256() -> str:
    return hashlib.sha256((JUDGE_MODEL + "\n" + JUDGE_SYSTEM + "\n" + JUDGE_USER).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ cổng kiểm tra đầu vào
def parse_dev_frozen(path: Path) -> dict:
    txt = Path(path).read_text(encoding="utf-8")
    m = re.search(r"sha256[^`]*`([0-9a-f]{64})`", txt)
    n = re.search(r"Số câu dev: \*\*(\d+)\*\*", txt)
    return {"sha256": m.group(1) if m else None, "n": int(n.group(1)) if n else None}


def check_dev_frozen(rows: list[dict], dev_frozen_path: Path) -> dict:
    fz, cur = parse_dev_frozen(dev_frozen_path), T.split_fingerprint(rows, "dev")
    if fz["sha256"] != cur["sha256"] or fz["n"] != cur["n"]:
        raise SystemExit(f"Dừng: tập dev lệch DEV_FROZEN.md (file {fz['sha256']} n={fz['n']}; hiện tại {cur['sha256']} n={cur['n']})")
    return {"sha256": cur["sha256"], "n": cur["n"]}


def dev_questions(rows: list[dict]) -> list[dict]:
    ids = set(T.split_fingerprint(rows, "dev")["ids"])
    return sorted((r for r in rows if r["id"] in ids), key=lambda r: r["id"])


def expected_behavior(q: dict) -> str:
    return "ask_clarify" if q["expected_behavior"].startswith("ask_clarify") else q["expected_behavior"]


def actual_behavior(b: str) -> str:
    return "ask_clarify" if b in ("ask_clarify", "multi_version") else ("answer" if b == "answer" else "refuse")


# ------------------------------------------------------------------ chỉ số thuần
def number_recall(gold: str, answer: str) -> float | None:
    g = G.extract_numbers(gold or "")
    if not g:
        return None
    a = G.extract_numbers(answer or "")
    return len(g & a) / len(g)


def citation_hit(answer: str, items: list[dict], spans: list[dict], ix, thr: float = 0.5) -> bool:
    """items: mục context theo thứ tự [1..n] (dict của RetrievalResult.context['items']); ix: ChunkIndex."""
    from rag.evaluation.retrieval_eval import item_interval
    ks = sorted({k for k in G.extract_citations(G.split_sources(answer)[0]) if 1 <= k <= len(items)})
    by_doc: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for k in ks:
        iv = item_interval(items[k - 1], ix)
        if iv:
            by_doc[iv[0]].append((iv[1], iv[2]))
    return any(T.union_coverage(by_doc.get(e["doc_id"], []), (e["char_start"], e["char_end"])) >= thr for e in spans)


def confusion(pairs: list[tuple[str, str]]) -> dict:
    m = {e: {a: 0 for a in BEHAVIORS} for e in BEHAVIORS}
    for e, a in pairs:
        m[e][a] += 1
    n = len(pairs)
    exp_ans = [(e, a) for e, a in pairs if e == "answer"]
    exp_ref = [(e, a) for e, a in pairs if e == "refuse"]
    return {"matrix": m, "n": n, "accuracy": sum(m[b][b] for b in BEHAVIORS) / n if n else None,
            "refuse_correct": (sum(1 for _, a in exp_ref if a == "refuse") / len(exp_ref)) if exp_ref else None, "n_expected_refuse": len(exp_ref),
            "refuse_wrong": (sum(1 for _, a in exp_ans if a == "refuse") / len(exp_ans)) if exp_ans else None, "n_expected_answer": len(exp_ans),
            "answer_asked_back": (sum(1 for _, a in exp_ans if a == "ask_clarify") / len(exp_ans)) if exp_ans else None}


def pct(v: list[float], p: float) -> float | None:
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    k = (len(v) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def mean(v: list[float]) -> float | None:
    v = [x for x in v if x is not None]
    return sum(v) / len(v) if v else None


# ------------------------------------------------------------------ judge
def parse_judge(text: str) -> dict | None:
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict) or d.get("diem") not in (0, 1, 2) or isinstance(d.get("diem"), bool):
        return None
    return {"diem": int(d["diem"]), "ly_do": str(d.get("ly_do", ""))[:300]}


class Judge:
    def __init__(self, client_fn, usage_log: Path | None = None, max_tokens: int = 1200) -> None:
        self._client_fn, self.usage_log, self.max_tokens = client_fn, usage_log, max_tokens
        self.cache: dict[str, dict] = {}
        self.input_tokens = self.output_tokens = self.calls = 0

    def cost(self) -> float:
        return self.input_tokens / 1e6 * JUDGE_PRICE["input"] + self.output_tokens / 1e6 * JUDGE_PRICE["output"]

    def score(self, question: str, gold: str, answer: str) -> dict:
        key = hashlib.sha256(json.dumps([question, gold, answer], ensure_ascii=False).encode("utf-8")).hexdigest()
        if key in self.cache:
            return {**self.cache[key], "cached": True}
        msgs = [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": JUDGE_USER.format(question=question, gold=gold, answer=answer)}]
        t0 = time.time()
        r = self._client_fn().chat.completions.create(model=JUDGE_MODEL, messages=msgs, max_completion_tokens=self.max_tokens,
                                                      response_format={"type": "json_object"})
        u = r.usage
        i, o = getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0
        self.input_tokens, self.output_tokens, self.calls = self.input_tokens + i, self.output_tokens + o, self.calls + 1
        d = parse_judge((r.choices[0].message.content or "").strip()) or {"diem": None, "ly_do": "judge trả JSON lỗi"}
        d = {**d, "input_tokens": i, "output_tokens": o, "seconds": round(time.time() - t0, 2)}
        self.cache[key] = d
        if self.usage_log:
            p = Path(self.usage_log)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": JUDGE_MODEL, "prompt_version": "e2e_judge",
                                    "input_tokens": i, "output_tokens": o, "seconds": d["seconds"]}, ensure_ascii=False) + "\n")
        return d


# ------------------------------------------------------------------ tổng hợp
def summarize_mode(recs: list[dict]) -> dict:
    cf = confusion([(r["expected"], r["actual"]) for r in recs])
    reasons = Counter(r["reason"] for r in recs if r["actual"] != "answer")
    ans = [r for r in recs if r["expected"] == "answer" and r["actual"] == "answer"]
    judged = [r["judge"]["diem"] for r in ans if r.get("judge") and r["judge"]["diem"] is not None]
    allans = [r for r in recs if r["expected"] == "answer"]
    lat = {}
    for k in ("retrieve", "decision", "generate", "total"):
        v = [r["timings"].get(k) for r in recs if r["timings"].get(k) is not None and (k != "generate" or r["usage"]["calls"] > 0)]
        lat[k] = {"n": len(v), "p50": pct(v, 50), "p95": pct(v, 95)}
    return {"confusion": cf, "refusal_reasons": dict(reasons),
            "answered_expected_answer": len(ans), "n_expected_answer": len(allans),
            "number_recall": mean([r["number_recall"] for r in ans]), "number_recall_n": sum(1 for r in ans if r["number_recall"] is not None),
            "judge_mean": mean(judged), "judge_dist": dict(Counter(judged)), "judge_n": len(judged),
            "judge_mean_all_answer_expected": (sum(judged) / len(allans)) if allans else None,  # câu answer bị từ chối/hỏi lại tính 0
            "citation_hit": mean([1.0 if r["citation_hit"] else 0.0 for r in ans if r["citation_hit"] is not None]),
            "citation_coverage": mean([r["citation_coverage"] for r in ans if r["citation_coverage"] is not None]),
            "latency": lat,
            "tokens": {"input": sum(r["usage"]["input_tokens"] for r in recs), "output": sum(r["usage"]["output_tokens"] for r in recs),
                       "calls": sum(r["usage"]["calls"] for r in recs)},
            "cost_usd": sum((r["usage"].get("cost_usd") or 0) for r in recs)}


def cited_items(pl) -> list[dict]:
    """Mục context đúng thứ tự đánh số [1..n] trong prompt: khi pipeline chỉ giữ văn bản điểm cao nhất (restricted_to_top_doc) thì lọc như pipeline."""
    if pl is None:
        return []
    items = list(pl.res.context.get("items", []))
    top = (pl.checks.get("versions") or {}).get("restricted_to_top_doc")
    return [it for it in items if it["citation"]["doc_id"] == top] if top else items


def snip(s: str, n: int = 200) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def f3(v, nd=3) -> str:
    return "—" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def summary_md(meta: dict, S: dict[str, dict], per_q: dict[str, list[dict]]) -> str:
    L = [f"# Đánh giá end-to-end trên DEV — run `{meta['run']}`", "",
         f"- Tập dev: **{meta['dev']['n']}** câu, sha256 `{meta['dev']['sha256'][:16]}…` (khớp DEV_FROZEN.md); questions.jsonl sha256 `{meta['questions_sha'][:16]}…` (chỉ đọc)",
         f"- Index: FROZEN.md sha256 `{meta['frozen_md_sha'][:16]}…` (FROZEN_2026-11-29d), khớp lần index gần nhất và file chunk trên đĩa",
         f"- Retrieval: {meta['retrieval']}; cổng: refuse nếu max_dense_cosine < {meta['refusal']['min_dense_cosine']} HOẶC max_bm25 < {meta['refusal']['min_bm25']} (chốt từ dev truy hồi)",
         f"- Mô hình trả lời: {meta['model']}, prompt trả lời {meta['prompt_version']} (sha256 `{meta['prompt_sha'][:12]}`) cho cả 3 chế độ; quyết định đa phiên bản: "
         f"v4_text | v5 exact | v5 fuzzy (ngưỡng {meta['fuzzy_threshold']}, có chốt numbers_ok)",
         f"- Judge: {JUDGE_MODEL}, thang 0/1/2, prompt cố định sha256 `{meta['judge_sha'][:16]}…`",
         f"- Chi phí trả lời {meta['cost_answer']:.4f} USD + judge {meta['cost_judge']:.4f} USD = **{meta['cost_answer'] + meta['cost_judge']:.4f} USD**", ""]
    L += meta.get("notes_md", [])
    names = list(S)
    L += ["## 1. Hành vi", "", "| chế độ | accuracy | refuse_correct | refuse_wrong (answer bị từ chối) | answer bị hỏi lại | lý do không trả lời |", "|---|---|---|---|---|---|"]
    for n in names:
        c = S[n]["confusion"]
        L.append(f"| {n} | {f3(c['accuracy'])} | {f3(c['refuse_correct'])} ({c['n_expected_refuse']} câu) | {f3(c['refuse_wrong'])} ({c['n_expected_answer']} câu) | "
                 f"{f3(c['answer_asked_back'])} | {', '.join(f'{k}={v}' for k, v in sorted(S[n]['refusal_reasons'].items()))} |")
    for n in names:
        m = S[n]["confusion"]["matrix"]
        L += ["", f"Ma trận nhầm lẫn — {n} (hàng = mong đợi, cột = thực tế)", "", "| mong đợi \\ thực tế | answer | refuse | ask_clarify |", "|---|---|---|---|"]
        L += [f"| {e} | {m[e]['answer']} | {m[e]['refuse']} | {m[e]['ask_clarify']} |" for e in BEHAVIORS]
    L += ["", "## 2. Chất lượng câu trả lời (chỉ câu mong đợi answer và thực tế được trả lời)", "",
          "| chế độ | n trả lời | number_recall (n) | judge TB | judge phân bố | judge TB tính cả câu bị từ chối/hỏi lại (=0) | citation_hit | citation_coverage |", "|---|---|---|---|---|---|---|---|"]
    for n in names:
        s = S[n]
        L.append(f"| {n} | {s['answered_expected_answer']}/{s['n_expected_answer']} | {f3(s['number_recall'])} ({s['number_recall_n']}) | {f3(s['judge_mean'])} | "
                 f"{dict(sorted(s['judge_dist'].items()))} | {f3(s['judge_mean_all_answer_expected'])} | {f3(s['citation_hit'])} | {f3(s['citation_coverage'])} |")
    L += ["", "## 3. Latency (giây), token, chi phí", "", "| chế độ | retrieve p50/p95 | decision p50/p95 (n) | generate p50/p95 | total p50/p95 | token vào | token ra | lần gọi | USD |",
          "|---|---|---|---|---|---|---|---|---|"]
    for n in names:
        s, l = S[n], S[n]["latency"]
        pp = lambda k: f"{f3(l[k]['p50'], 2)} / {f3(l[k]['p95'], 2)}"
        L.append(f"| {n} | {pp('retrieve')} | {pp('decision')} ({l['decision']['n']}) | {pp('generate')} | {pp('total')} | {s['tokens']['input']} | {s['tokens']['output']} | {s['tokens']['calls']} | {s['cost_usd']:.4f} |")
    L += ["", "(retrieve đã loại warm-up; decision chỉ có ở v5 khi phát hiện nhiều phiên bản; generate = tổng thời gian các lần gọi LLM của câu.)", "",
          "## 4. Câu sai hành vi hoặc judge = 0", ""]
    for n in names:
        bad = [r for r in per_q[n] if r["expected"] != r["actual"] or (r.get("judge") and r["judge"]["diem"] == 0)]
        L += [f"### {n} ({len(bad)} câu)", "", "| id | câu hỏi | mong đợi → thực tế (lý do) | judge | trích câu trả lời |", "|---|---|---|---|---|"]
        for r in bad:
            j = r["judge"]["diem"] if r.get("judge") else "—"
            L.append(f"| {r['id']} | {snip(r['question'], 90).replace('|', '/')} | {r['expected']} → {r['actual']} ({r['reason'] or '-'}) | {j} | {snip(r['answer']).replace('|', '/').replace(chr(10), ' ')} |")
        L.append("")
    return "\n".join(L)


# ------------------------------------------------------------------ tính lại (rescore) từ run đã lưu, không gọi API (trừ judge cho câu đổi đáp án vàng)
def norm_ws(s: str) -> str:
    return " ".join((s or "").split())


def span_key(q: dict) -> list[tuple]:
    return [(e["doc_id"], e["char_start"], e["char_end"]) for e in q.get("expected") or []]


def compact_ctx(items: list[dict]) -> list[dict]:
    """Phần của mục context cần để tính lại citation_hit (id, parent, truncated, text); lưu vào per_question để rescore khỏi truy hồi lại."""
    return [{"id": it.get("id"), "parent": bool(it.get("parent")), "truncated": bool(it.get("truncated")), "text": it.get("text") or ""} for it in items]


def find_baseline(eval_dir: Path, questions_sha: str) -> list[dict] | None:
    """Bản questions.jsonl (hiện tại hoặc .bak) có sha256 = sha lúc chạy run; không có thì None."""
    from rag.evaluation.retrieval_eval import sha256_file
    for p in sorted(Path(eval_dir).glob("questions.jsonl*")):
        if p.is_file() and sha256_file(p) == questions_sha:
            return T.load_questions(p)
    return None


def rescore(recs: list[dict], cur_rows: list[dict], base_rows: list[dict] | None, ctx_fn, judge_fn, ix, thr: float = 0.5, use_judge: bool = True) -> tuple[list[dict], dict]:
    """Tính lại chỉ số của các bản ghi per_question theo questions.jsonl HIỆN TẠI.

    - câu không còn trong dev (bị Loại, đổi split, không còn accepted/edited) -> bỏ;
    - span đổi -> tính lại citation_hit (ctx_fn(rec) -> (mục context, có_dựng_lại); ưu tiên rec['ctx'] đã lưu);
    - đáp án vàng đổi -> tính lại number_recall và chấm lại judge (judge_fn(question, gold, answer));
    - hành vi mong đợi đổi -> cập nhật ma trận nhầm lẫn.
    Span/đáp án vàng LÚC CHẠY lấy từ rec['gold'/'spans'] (run mới) hoặc từ base_rows (bản questions.jsonl có sha khớp lúc chạy);
    không biết thì tính lại citation, giữ judge cũ và ghi vào notes['khong_ro_ban_cu']."""
    cur = {r["id"]: r for r in cur_rows}
    dev_ids = {r["id"] for r in cur_rows if r["review"]["status"] in T.SCORED and r.get("split") == "dev"}
    base = {r["id"]: r for r in base_rows} if base_rows else {}
    N: dict = {"dropped": {}, "question_changed": [], "span_changed": [], "gold_changed": [], "behavior_changed": [], "khong_ro_ban_cu": [],
               "citation_recomputed": [], "rejudged": [], "judge_kept_unknown": [], "ctx_rebuilt": [], "judge_failed": []}
    out: list[dict] = []
    seen: set[str] = set()
    for rec in recs:
        qid = rec["id"]
        q = cur.get(qid)
        if qid not in dev_ids:
            N["dropped"][qid] = "không còn trong dev" + (f" (status={q['review']['status']}, split={q.get('split') or '-'})" if q else " (không còn trong questions.jsonl)")
            continue
        b = base.get(qid)
        gold0 = rec["gold"] if "gold" in rec else (b.get("answer_ref") if b else None)
        spans0 = [tuple(x) for x in rec["spans"]] if "spans" in rec else (span_key(b) if b else None)
        beh0 = rec["expected"]
        r = dict(rec)
        exp, act = expected_behavior(q), rec["actual"]
        r["expected"] = exp
        span_changed = None if spans0 is None else spans0 != span_key(q)
        gold_changed = None if gold0 is None else norm_ws(gold0) != norm_ws(q.get("answer_ref", ""))
        if qid not in seen:
            if norm_ws(q["question"]) != norm_ws(rec["question"]):
                N["question_changed"].append(qid)
            if exp != beh0:
                N["behavior_changed"].append(qid)
            if span_changed is None or gold_changed is None:
                N["khong_ro_ban_cu"].append(qid)
            if span_changed:
                N["span_changed"].append(qid)
            if gold_changed:
                N["gold_changed"].append(qid)
        if exp == "answer" and act == "answer":
            r["number_recall"] = number_recall(q.get("answer_ref", ""), rec["answer"])
            if span_changed is not False or rec.get("citation_hit") is None:
                items, rebuilt = ctx_fn(rec)
                r["citation_hit"] = citation_hit(rec["answer"], items, q.get("expected") or [], ix, thr)
                N["citation_recomputed"].append((qid, rec["mode"]))
                if rebuilt:
                    N["ctx_rebuilt"].append((qid, rec["mode"]))
            if (gold_changed is True or rec.get("judge") is None) and use_judge:
                try:
                    r["judge"] = judge_fn(q["question"], q.get("answer_ref", ""), rec["answer"])
                    N["rejudged"].append((qid, rec["mode"]))
                except Exception as e:  # noqa: BLE001
                    N["judge_failed"].append((qid, rec["mode"], str(e)[:80]))
            elif gold_changed is None and rec.get("judge") is not None:
                N["judge_kept_unknown"].append((qid, rec["mode"]))
        else:
            r["number_recall"] = r["citation_hit"] = r["judge"] = None
        out.append(r)
        seen.add(qid)
    N["new_dev_not_in_run"] = sorted(dev_ids - {r["id"] for r in recs})
    return out, N


def rescore_notes_md(N: dict, judge_calls: int, judge_cost: float, src: str, baseline: str) -> list[str]:
    L = ["## 0. Tính lại (rescore) từ run đã lưu, không gọi lại LLM trả lời", "",
         f"- Run gốc: `{src}`; questions.jsonl lúc chạy: {baseline}.",
         f"- Bỏ {len(N['dropped'])} câu không còn trong dev: " + (", ".join(f"{k} [{v}]" for k, v in sorted(N['dropped'].items())) or "không có"),
         f"- Span đổi → tính lại citation_hit: {len(N['span_changed'])} câu ({', '.join(N['span_changed']) or '-'}); số lần tính lại citation (câu × chế độ): {len(N['citation_recomputed'])}",
         f"- Đáp án vàng đổi → tính lại number_recall + judge: {len(N['gold_changed'])} câu ({', '.join(N['gold_changed']) or '-'})",
         f"- **Judge chấm lại: {judge_calls} lần gọi, chi phí {judge_cost:.4f} USD**; lỗi judge: {len(N['judge_failed'])}",
         f"- Hành vi mong đợi đổi: {', '.join(N['behavior_changed']) or '-'}",
         f"- Câu hỏi đổi so với lúc chạy (câu trả lời là của câu hỏi cũ, nên xem lại): {', '.join(N['question_changed']) or '-'}",
         f"- Câu dev chưa có trong run (không chấm được): {', '.join(N['new_dev_not_in_run']) or '-'}"]
    if N["ctx_rebuilt"]:
        L.append(f"- Run này không lưu context: citation_hit của {len(N['ctx_rebuilt'])} (câu × chế độ) tính trên context dựng lại từ truy hồi c2/hybrid hiện tại "
                 "(cùng index, không gọi LLM) nên là xấp xỉ.")
    if N["khong_ro_ban_cu"]:
        L.append(f"- Không biết span/đáp án vàng lúc chạy (không có bản questions.jsonl khớp sha): {', '.join(N['khong_ro_ban_cu'])}; "
                 "với các câu này citation được tính lại và judge cũ được giữ nguyên.")
    L += ["", "Latency, token, chi phí trả lời lấy nguyên từ run gốc (chỉ gồm các câu còn lại).", ""]
    return L


# ------------------------------------------------------------------ test: nhóm + bootstrap CI
def group_of(q: dict) -> str:
    return "human" if q.get("created_by") == "human" or q.get("source") == "human" else "llm"


def bootstrap_ci(values: list, n: int = 1000, seed: int = 42, alpha: float = 0.05):
    """(mean, lo, hi): percentile bootstrap, resample có hoàn lại theo câu, random.Random(seed)."""
    import random
    v = [x for x in values if x is not None]
    if not v:
        return None
    rng = random.Random(seed)
    m = len(v)
    means = sorted(sum(v[rng.randrange(m)] for _ in range(m)) / m for _ in range(n))
    return sum(v) / m, means[int(n * alpha / 2)], means[min(n - 1, int(n * (1 - alpha / 2)))]


def ci_values(recs: list[dict]) -> dict:
    acc = [1.0 if r["expected"] == r["actual"] else 0.0 for r in recs]
    judge = [float(r["judge"]["diem"]) for r in recs if r.get("judge") and r["judge"]["diem"] is not None]
    return {"accuracy": bootstrap_ci(acc), "judge": bootstrap_ci(judge), "n": len(recs), "n_judge": len(judge)}


def fmt_ci(c) -> str:
    return "—" if not c else f"{c[0]:.3f} [{c[1]:.3f}; {c[2]:.3f}]"


def test_summary_md(meta: dict, per_q: dict, group_map: dict) -> str:
    """Báo cáo test: hệ thống chính (v5_fuzzy, cổng OR) + ablation; ba nhóm toàn bộ / LLM-sinh / human; CI bootstrap 95% (1000, seed 42)."""
    modes = list(per_q)
    groups = [("toàn bộ", None), ("LLM-sinh", "llm"), ("human", "human")]
    head = summary_md(meta, {m: summarize_mode(per_q[m]) for m in modes}, per_q).split("## 1. Hành vi", 1)[0]
    head = (head.replace("# Đánh giá end-to-end trên DEV", "# Đánh giá end-to-end trên TEST (chạy một lần, chỉ để báo cáo)")
            .replace("- Tập dev:", "- Tập test:").replace("(khớp DEV_FROZEN.md)", "(khớp TESTSET_FROZEN.md)")
            .replace("cho cả 3 chế độ; quyết định đa phiên bản: v4_text | v5 exact | v5 fuzzy (ngưỡng", "cho mọi chế độ; quyết định đa phiên bản: v4_text | v5 exact | v5 fuzzy (ngưỡng"))
    L = [head.rstrip(), "",
         f"- Hệ thống chính: **v5_fuzzy** (cổng OR); ablation: v4_text, v5_exact (cùng cổng OR) và v5_fuzzy_dense (cổng chỉ dense < {meta['refusal']['min_dense_cosine']})",
         "- Kết quả test KHÔNG dùng để chọn/chỉnh tham số (docs/eval_plan_final.md mục 5).", "",
         "## Độ tin cậy: accuracy và judge TB, bootstrap 95% (1000 lần, seed 42)", "",
         "| nhóm | chế độ | n | accuracy [95% CI] | n judge | judge TB [95% CI] |", "|---|---|---|---|---|---|"]
    for gname, g in groups:
        for m in modes:
            recs = [r for r in per_q[m] if g is None or group_map[r["id"]] == g]
            c = ci_values(recs)
            L.append(f"| {gname} | {m} | {c['n']} | {fmt_ci(c['accuracy'])} | {c['n_judge']} | {fmt_ci(c['judge'])} |")
    for gname, g in groups:
        pq = {m: [r for r in per_q[m] if g is None or group_map[r["id"]] == g] for m in modes}
        S = {m: summarize_mode(pq[m]) for m in modes}
        n_q = len(next(iter(pq.values())))
        body = summary_md(meta, S, pq).split("## 1. Hành vi", 1)[1]
        L += ["", f"# Nhóm: {gname} ({n_q} câu)", "", "## 1. Hành vi" + body]
    return chr(10).join(L)
