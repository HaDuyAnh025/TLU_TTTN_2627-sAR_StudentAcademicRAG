"""Phần thuần của việc chọn và báo cáo v2 (docs/eval_plan_v2.md): cấu hình ô lưới, ngưỡng cổng, quy tắc chọn, dùng lại lời gọi giống hệt.

Không tự tạo kết nối: LLM, embedder do người gọi đưa vào.
"""
from __future__ import annotations

import hashlib
import json
import time

from rag.evaluation import retrieval_eval as RE
from rag.generation import e2e_eval as E

NORMS, GATES = ("b0", "b1", "b2"), ("g0", "g1", "g2")
BASELINE = "v1"
BLOCK_ALL = 2.0   # ngưỡng cosine không thể đạt: pipeline làm hết bước tiền xử lý + truy hồi rồi từ chối, không gọi LLM sinh (để đo tín hiệu cổng)


def cell_name(norm: str, gate: str) -> str:
    return f"{norm}_{gate}"


def v2_config(norm: str = "b0", gate: str = "g0", thresholds: dict | None = None, rewrite: bool = True) -> dict:
    th = (thresholds or {}).get(norm, {})
    return {"rewrite": {"enabled": rewrite, "max_history": 3, "max_tokens": 120}, "normalize": {"mode": norm, "max_tokens": 120},
            "gate": {"mode": gate, "g1": th.get("g1") or {}, "g2": th.get("g2") or {}}, "answer_cache": {"enabled": False}}


V1_CONFIG = v2_config(rewrite=False)


# ------------------------------------------------------------------ dùng lại lời gọi giống hệt (giữ chi phí và độ trễ như gọi thật)
class Clock:
    """Cộng dồn số giây "tiết kiệm được" nhờ dùng lại, để cộng trả vào latency của câu đang chạy."""

    def __init__(self) -> None:
        self.saved = 0.0


class MemoLLM:
    def __init__(self, inner, clock: Clock) -> None:
        self.inner, self.clock, self.memo, self.spent = inner, clock, {}, []

    def chat(self, messages, prompt_version=None, response_format=None, max_tokens=None):
        key = hashlib.sha256(json.dumps([messages, prompt_version, response_format, max_tokens], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        if key in self.memo:
            self.clock.saved += self.memo[key].seconds
            return self.memo[key]
        r = self.inner.chat(messages, prompt_version, response_format=response_format, max_tokens=max_tokens)
        self.memo[key] = r
        self.spent.append(r)
        return r

    def _get_client(self):
        return self.inner._get_client()


class MemoEmbedder:
    def __init__(self, inner, clock: Clock) -> None:
        self.inner, self.clock, self.memo = inner, clock, {}

    def embed(self, text: str):
        if text in self.memo:
            vec, secs = self.memo[text]
            self.clock.saved += secs
            return vec
        t = time.perf_counter()
        vec = self.inner.embed(text)
        self.memo[text] = (vec, time.perf_counter() - t)
        return vec


# ------------------------------------------------------------------ ngưỡng cổng
def pick_thresholds(signals: list[dict]) -> dict:
    """signals: [{expected, dense, bm25, n_terms}] của MỘT chế độ chuẩn hóa. Quy tắc như v1: mỗi tín hiệu chọn riêng, giữ >= 95% câu answer."""
    def one(value) -> dict | None:
        pos = [value(s) for s in signals if s["expected"] == "answer" and value(s) is not None]
        neg = [value(s) for s in signals if s["expected"] == "refuse" and value(s) is not None]
        return RE.pick_threshold(RE.threshold_curve(pos, neg), 0.05)

    dense = one(lambda s: s["dense"])
    per_term = one(lambda s: s["bm25"] / s["n_terms"] if s["bm25"] is not None and s["n_terms"] else None)
    return {"g1": {"min_dense_cosine": dense["threshold"] if dense else None},
            "g2": {"min_dense_cosine": dense["threshold"] if dense else None, "min_bm25_per_term": per_term["threshold"] if per_term else None},
            "chi_tiet": {"dense": dense, "bm25_per_term": per_term, "n_answer": sum(s["expected"] == "answer" for s in signals),
                         "n_refuse": sum(s["expected"] == "refuse" for s in signals)}}


# ------------------------------------------------------------------ chỉ số + quy tắc chọn
def system_metrics(recs: list[dict], retr: list[dict]) -> dict:
    s = E.summarize_mode(recs)
    c = s["confusion"]
    by_id = {r["id"]: r for r in retr}
    ans = [r for r in recs if r["expected"] == "answer"]
    rab = [((by_id.get(r["id"]) or {}).get("metrics") or {}).get("recall@budget", 0.0) for r in ans]   # chặn trước truy hồi = 0
    return {"n": len(recs), "accuracy": c["accuracy"], "n_correct": sum(r["expected"] == r["actual"] for r in recs),
            "refuse_correct": c["refuse_correct"], "refuse_correct_n": sum(r["expected"] == "refuse" and r["actual"] == "refuse" for r in recs),
            "n_refuse": c["n_expected_refuse"], "refuse_wrong": c["refuse_wrong"], "judge": s["judge_mean"], "judge_n": s["judge_n"],
            "number_recall": s["number_recall"], "recall_budget": E.mean(rab), "cost_usd": s["cost_usd"], "latency_p50": E.pct([r["latency_s"] for r in recs], 50)}


def select(cells: dict[str, dict], baseline: dict, dev_recall: dict[str, float], base_recall: float) -> dict:
    """cells: {tên: system_metrics trên dev ∪ dev2}; dev_recall: Recall@budget câu answer của DEV theo ô.
    Ràng buộc: refuse_correct giảm <= 1 câu và Recall@budget (dev) giảm <= 0,02 so với v1; rồi accuracy cao nhất, chi phí thấp, latency thấp."""
    checks = {}
    for name, m in cells.items():
        why = []
        if m["refuse_correct_n"] < baseline["refuse_correct_n"] - 1:
            why.append(f"refuse_correct {m['refuse_correct_n']} < {baseline['refuse_correct_n']} - 1")
        if dev_recall[name] < base_recall - 0.02 - 1e-9:
            why.append(f"R@budget dev {dev_recall[name]:.4f} < {base_recall:.4f} - 0.02")
        checks[name] = why
    ok = [n for n, why in checks.items() if not why]
    if not ok:
        return {"winner": cell_name("b0", "g0"), "eligible": [], "rejected": checks, "reason": "không ô nào đạt ràng buộc: v2 = A + b0 + g0"}
    best = max(cells[n]["n_correct"] for n in ok)
    top = [n for n in ok if cells[n]["n_correct"] == best]
    winner = min(top, key=lambda n: (round(cells[n]["cost_usd"], 6), cells[n]["latency_p50"] or 0.0, n))
    reason = f"accuracy cao nhất trong các ô đạt ràng buộc ({best}/{cells[winner]['n']})"
    if len(top) > 1:
        reason += f"; hòa accuracy giữa {', '.join(sorted(top))}: chọn chi phí thấp rồi latency thấp"
    return {"winner": winner, "eligible": sorted(ok), "rejected": {n: w for n, w in checks.items() if w}, "reason": reason}


def paired_diff(a: list[dict], b: list[dict]) -> tuple | None:
    """Bootstrap hiệu accuracy ghép cặp (b - a) theo id."""
    ca = {r["id"]: float(r["expected"] == r["actual"]) for r in a}
    return E.bootstrap_ci([float(r["expected"] == r["actual"]) - ca[r["id"]] for r in b if r["id"] in ca])
