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
}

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
