"""Luồng trả lời: chặn sớm -> retrieval -> từ chối theo ngưỡng -> phát hiện đa phiên bản -> sinh có trích dẫn -> hậu kiểm.

    answer(query, user_ctx=None) -> AnswerResult

Mọi tham số (mô hình, ngưỡng từ chối, hành vi đa phiên bản, retrieval mặc định) đọc từ configs/llm.yaml và configs/retrieval.yaml.
Retriever và LLM được inject để test không cần mạng.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from rag.generation import guardrails as G
from rag.generation import prompts as P
from rag.generation.llm import OpenAILLM, cost_usd, llm_config

BEHAVIORS = ("answer", "refuse", "ask_clarify", "multi_version")


@dataclass
class AnswerResult:
    question: str
    answer: str
    behavior: str                                   # answer | refuse | ask_clarify | multi_version
    reason: str | None = None                       # personal_info | low_score | no_results | not_in_context | citation_failed | need_khoa
    citations: dict[int, dict] = field(default_factory=dict)   # k -> {doc_id, breadcrumb, page_start, page_end, source_url, scope, excerpt}
    checks: dict = field(default_factory=dict)
    retrieval: dict = field(default_factory=dict)   # tóm tắt RetrievalResult (không có embed_text/content đầy đủ)
    usage: dict = field(default_factory=dict)       # calls, input_tokens, output_tokens, cost_usd
    timings: dict = field(default_factory=dict)     # giây
    prompt_version: str = ""
    prompt_sha256: str = ""
    model: str = ""
    followup: dict | None = None                    # ask_clarify: {"type": "khoa", "options": [...]}

    def to_dict(self) -> dict:
        d = asdict(self)
        d["citations"] = {str(k): v for k, v in self.citations.items()}
        return d


def _excerpt(text: str, n: int = 400) -> str:
    body = text.split("] ", 1)[1] if text.startswith("[") and "] " in text else text
    body = " ".join(body.split())
    return body if len(body) <= n else body[:n].rstrip() + "…"


def hybrid_score(res) -> float | None:
    """Điểm RRF cao nhất (chế độ có hybrid); None nếu chế độ không có RRF."""
    rrf = (res.candidates or {}).get("rrf")
    if rrf:
        return float(rrf[0]["score"])
    if res.mode == "hybrid" and res.final:
        return float(res.final[0]["final_score"])
    return None


def summarize_retrieval(res) -> dict:
    pq = res.parsed_query
    return {"config": res.config, "mode": res.mode,
            "parsed_query": {"khoa": pq.khoa, "bac_dao_tao": pq.bac_dao_tao, "hoc_ky": pq.hoc_ky, "nam_hoc": pq.nam_hoc,
                             "ma_hoc_phan": pq.ma_hoc_phan, "flags": pq.flags},
            "filters": res.filters, "hybrid_score": hybrid_score(res), "max_rerank_logit": res.max_rerank_logit,
            "max_rerank_score": res.max_rerank_score,
            "top": [{"chunk_id": c["chunk_id"], "doc_id": c["payload"]["doc_id"], "score": round(float(c["final_score"]), 4),
                     "khoa": [c["payload"].get("khoa_tu"), c["payload"].get("khoa_den")]} for c in res.final],
            "n_context": len(res.context.get("items", [])), "context_tokens": res.context.get("tokens"), "timings": res.timings}


class Pipeline:
    def __init__(self, cfg: dict | None = None, retriever=None, llm=None) -> None:
        self.cfg = cfg or llm_config()
        self._retriever, self._llm = retriever, llm

    @property
    def retriever(self):
        if self._retriever is None:
            from rag.retrieval.retriever import Retriever
            self._retriever = Retriever()
        return self._retriever

    @property
    def llm(self):
        if self._llm is None:
            self._llm = OpenAILLM(self.cfg)
        return self._llm

    # ---------------------------------------------------------------- tiện ích
    def _base(self, question: str) -> dict:
        v = self.cfg["prompt_version"]
        return {"question": question, "prompt_version": v, "prompt_sha256": P.prompt_sha256(v), "model": self.cfg["model"]}

    def contact_for(self, question: str) -> str:
        q = question.lower()
        for c in self.cfg.get("contacts") or []:
            if any(k in q for k in c["keywords"]):
                return c["department"]
        return self.cfg.get("default_contact", "phòng chức năng của Trường")

    def _usage(self, calls: list) -> dict:
        i, o = sum(c.input_tokens for c in calls), sum(c.output_tokens for c in calls)
        return {"calls": len(calls), "input_tokens": i, "output_tokens": o, "cost_usd": cost_usd(self.cfg, i, o)}

    def _items(self, res) -> tuple[list[dict], dict]:
        """Mục context đã đánh số [1..n] (kèm phạm vi áp dụng) và dict trích dẫn."""
        by_chunk = {c["chunk_id"]: c["payload"] for c in res.final}
        items, cites = [], {}
        for k, it in enumerate(res.context.get("items", []), 1):
            pl = next((by_chunk[ch] for ch in it["children"] if ch in by_chunk), {})
            scope = P.scope_label(pl.get("khoa_tu"), pl.get("khoa_den"))
            items.append({"text": it["text"], "scope": scope})
            c = it["citation"]
            cites[k] = {"doc_id": c["doc_id"], "breadcrumb": c["breadcrumb"], "page_start": c["page_start"], "page_end": c["page_end"],
                        "source_url": c["source_url"], "scope": scope, "excerpt": _excerpt(it["text"])}
        return items, cites

    # ---------------------------------------------------------------- luồng chính
    def answer(self, query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None) -> AnswerResult:
        t_all = time.perf_counter()
        cfg, base = self.cfg, self._base(query)
        timings: dict[str, float] = {}

        # 1. Chặn sớm: thông tin cá nhân của một người cụ thể
        if (cfg.get("personal_info") or {}).get("enabled", True):
            personal, why = G.is_personal_query(query)
            if personal:
                timings["total"] = round(time.perf_counter() - t_all, 4)
                return AnswerResult(answer=cfg["personal_info"]["message"], behavior="refuse", reason="personal_info",
                                    checks={"personal_info": why}, usage=self._usage([]), timings=timings, **base)

        # 2. Retrieval
        rcfg = cfg.get("retrieval") or {}
        t = time.perf_counter()
        res = self.retriever.retrieve(query, config or rcfg.get("config", "c2"), mode or rcfg.get("mode", "hybrid"), user_ctx)
        timings["retrieve"] = round(time.perf_counter() - t, 4)
        summary = summarize_retrieval(res)
        items, cites = self._items(res)
        checks: dict = {}

        def refuse(msg: str, reason: str, followup=None, behavior="refuse", extra_checks=None) -> AnswerResult:
            timings["total"] = round(time.perf_counter() - t_all, 4)
            return AnswerResult(answer=msg, behavior=behavior, reason=reason, citations=cites if reason == "citation_failed" else {},
                                checks={**checks, **(extra_checks or {})}, retrieval=summary, usage=self._usage(calls), timings=timings,
                                followup=followup, **base)

        calls: list = []
        # 3. Từ chối khi điểm retrieval dưới ngưỡng (ngưỡng null = chưa bật)
        rf = cfg.get("refusal") or {}
        hs = summary["hybrid_score"]
        checks["refusal"] = {"hybrid_score": hs, "max_rerank_logit": res.max_rerank_logit,
                             "min_hybrid_score": rf.get("min_hybrid_score"), "min_rerank_logit": rf.get("min_rerank_logit")}
        if not items:
            return refuse(P.MSG_NO_RESULTS.format(contact=self.contact_for(query)), "no_results")
        if rf.get("min_hybrid_score") is not None and hs is not None and hs < rf["min_hybrid_score"]:
            return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "low_score")
        if rf.get("min_rerank_logit") is not None and res.max_rerank_logit is not None and res.max_rerank_logit < rf["min_rerank_logit"]:
            return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "low_score")

        # 4. Đa phiên bản theo khóa (chỉ khi câu hỏi và user_ctx đều không có khóa)
        multi = False
        if res.parsed_query.khoa is None:
            versions = G.detect_versions([c["payload"] for c in res.final])
            if versions:
                labels = [P.scope_label(v["khoa_tu"], v["khoa_den"]) for v in versions]
                checks["versions"] = {"detected": True, "scopes": labels, "behavior": cfg.get("multi_version", "ask_clarify")}
                if cfg.get("multi_version", "ask_clarify") == "ask_clarify":
                    msg = f"{P.MSG_ASK_KHOA} (Có các phiên bản áp dụng cho: {'; '.join(labels)}.)"
                    return refuse(msg, "need_khoa", followup={"type": "khoa", "options": labels}, behavior="ask_clarify")
                multi = True
            else:
                checks["versions"] = {"detected": False}

        # 5. Sinh câu trả lời có đánh số [1]..[n]
        messages = P.build_messages(base["prompt_version"], query, items, user_ctx, multi_version=multi)
        context_text = "\n".join(f"{i['scope']}\n{i['text']}" for i in items)  # gồm nhãn phạm vi (số khóa) đã đưa vào prompt
        t = time.perf_counter()
        r = self.llm.chat(messages, base["prompt_version"])
        calls.append(r)
        text = r.text

        # model tự nói không tìm thấy (không trích dẫn) -> từ chối, không coi là lỗi hậu kiểm
        if not G.extract_citations(text) and any(m in text.lower() for m in P.MSG_MODEL_NOT_FOUND_MARKERS) and len(text) < 600:
            timings["generate"] = round(time.perf_counter() - t, 4)
            checks["model_refusal"] = True
            return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")

        # 6. Hậu kiểm + sinh lại tối đa max_regenerations lần
        n = len(items)
        regens = 0
        while True:
            tc = time.perf_counter()
            cit = G.check_citations(text, n)
            bad = G.unsupported_values(text, context_text, query)
            timings["check"] = round(timings.get("check", 0) + time.perf_counter() - tc, 4)
            problems = []
            if cit["invalid"]:
                problems.append(f"có trích dẫn không hợp lệ {cit['invalid']} (chỉ có [1]..[{n}])")
            elif not cit["ok"]:
                problems.append("thiếu trích dẫn [k]")
            if bad["numbers"] or bad["codes"]:
                problems.append("số liệu/mã học phần không có trong văn bản: " + ", ".join(bad["numbers"] + bad["codes"]))
            if not problems or regens >= int(cfg.get("max_regenerations", 1)):
                break
            regens += 1
            r = self.llm.chat(messages + [{"role": "assistant", "content": text}, {"role": "user", "content": P.regen_feedback(problems)}],
                              base["prompt_version"])
            calls.append(r)
            text = r.text
        timings["generate"] = round(sum(c.seconds for c in calls), 4)
        checks["regenerations"] = regens
        checks["citations"] = cit
        checks["numbers"] = {"unsupported_numbers": bad["numbers"], "unsupported_codes": bad["codes"], "dropped_sentences": 0}

        if not cit["ok"]:  # vẫn không đạt sau khi sinh lại: không chắc chắn, kèm danh sách nguồn
            src = "\n".join(f"[{k}] {c['breadcrumb']} (trang {c['page_start']}-{c['page_end']})" for k, c in cites.items())
            return refuse(P.MSG_UNCERTAIN.format(contact=self.contact_for(query)) + "\n" + src, "citation_failed")
        if bad["numbers"] or bad["codes"]:  # vẫn còn số không có căn cứ: bỏ câu chứa số đó và ghi chú
            text, dropped = G.drop_unsupported_sentences(text, bad)
            checks["numbers"]["dropped_sentences"] = dropped
            cit2 = G.check_citations(text, n)
            checks["citations"] = cit2
            if not cit2["ok"]:
                src = "\n".join(f"[{k}] {c['breadcrumb']} (trang {c['page_start']}-{c['page_end']})" for k, c in cites.items())
                return refuse(P.MSG_UNCERTAIN.format(contact=self.contact_for(query)) + "\n" + src, "citation_failed")
            text = text + "\n\n" + P.NOTE_DROPPED

        timings["total"] = round(time.perf_counter() - t_all, 4)
        return AnswerResult(answer=text, behavior="multi_version" if multi else "answer", reason=None, citations=cites, checks=checks,
                            retrieval=summary, usage=self._usage(calls), timings=timings, **base)

    # ---------------------------------------------------------------- dry-run chi phí
    def estimate(self, questions: list[str], user_ctx: dict | None = None, out_tokens: tuple[int, int] = (150, 450)) -> list[dict]:
        """Không gọi LLM: chạy retrieval, dựng prompt, đếm token đầu vào (tiktoken cl100k_base) và ước tính chi phí."""
        from rag.embedding.openai_embedder import count_tokens
        rows = []
        rcfg = self.cfg.get("retrieval") or {}
        for q in questions:
            personal, why = G.is_personal_query(q) if (self.cfg.get("personal_info") or {}).get("enabled", True) else (False, "")
            if personal:
                rows.append({"question": q, "behavior": "refuse (chặn sớm, không gọi LLM)", "input_tokens": 0, "calls": 0})
                continue
            res = self.retriever.retrieve(q, rcfg.get("config", "c2"), rcfg.get("mode", "hybrid"), user_ctx)
            items, _ = self._items(res)
            summ = summarize_retrieval(res)
            msgs = P.build_messages(self.cfg["prompt_version"], q, items, user_ctx)
            tin = sum(count_tokens([m["content"] for m in msgs]))
            versions = G.detect_versions([c["payload"] for c in res.final]) if res.parsed_query.khoa is None else []
            skip = (not items) or (versions and self.cfg.get("multi_version", "ask_clarify") == "ask_clarify")
            rf = self.cfg.get("refusal") or {}
            if rf.get("min_hybrid_score") is not None and summ["hybrid_score"] is not None and summ["hybrid_score"] < rf["min_hybrid_score"]:
                skip = True
            lo, hi = out_tokens
            rows.append({"question": q, "behavior": "hỏi lại/từ chối (không gọi LLM)" if skip else "gọi LLM", "input_tokens": 0 if skip else tin,
                         "calls": 0 if skip else 1, "out_low": lo, "out_high": min(hi, self.cfg.get("max_output_tokens", 600)),
                         "hybrid_score": summ["hybrid_score"], "n_context": len(items),
                         "versions": [P.scope_label(v["khoa_tu"], v["khoa_den"]) for v in versions]})
        return rows


_default: Pipeline | None = None


def answer(query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None) -> AnswerResult:
    global _default
    if _default is None:
        _default = Pipeline()
    return _default.answer(query, user_ctx, config, mode)
