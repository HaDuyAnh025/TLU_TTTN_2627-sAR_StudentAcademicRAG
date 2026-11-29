"""Luồng trả lời: (a) chặn câu hỏi cá nhân -> (b) cổng độ liên quan -> (c) phát hiện đa phiên bản -> (d) sinh câu trả lời có trích dẫn + hậu kiểm.

    answer(query, user_ctx=None) -> AnswerResult

Mọi tham số (mô hình, ngưỡng, hành vi đa phiên bản, retrieval mặc định) đọc từ configs/llm.yaml và configs/retrieval.yaml.
Cổng độ liên quan dùng max_dense_cosine / max_rerank_logit (KHÔNG dùng điểm RRF); ngưỡng null = tắt.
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


@dataclass
class Plan:
    """Kết quả các bước (a)–(c): quyết định trước khi gọi LLM."""
    res: object
    summary: dict
    items: list
    cites: dict
    decision: str                                   # generate | refuse_no_results | refuse_low_score | ask_clarify
    multi: bool = False
    top_doc: bool = False
    decide_versions: bool = False                   # nhiều phiên bản: để LLM quyết định (KHÔNG_TÌM_THẤY / KHÁC_THEO_KHÓA / GIỐNG_NHAU)
    versions: list = field(default_factory=list)
    checks: dict = field(default_factory=dict)


def _excerpt(text: str, n: int = 400) -> str:
    body = text.split("] ", 1)[1] if text.startswith("[") and "] " in text else text
    body = " ".join(body.split())
    return body if len(body) <= n else body[:n].rstrip() + "…"


def summarize_retrieval(res) -> dict:
    pq = res.parsed_query
    return {"config": res.config, "mode": res.mode,
            "parsed_query": {"khoa": pq.khoa, "bac_dao_tao": pq.bac_dao_tao, "hoc_ky": pq.hoc_ky, "nam_hoc": pq.nam_hoc,
                             "ma_hoc_phan": pq.ma_hoc_phan, "flags": pq.flags},
            "filters": res.filters, "max_dense_cosine": res.max_dense_cosine, "max_bm25": res.max_bm25,
            "max_rerank_logit": res.max_rerank_logit, "max_rerank_score": res.max_rerank_score,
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
        """Mục context đã đánh số [1..n] (kèm phạm vi áp dụng, doc_id) và dict trích dẫn."""
        by_chunk = {c["chunk_id"]: c["payload"] for c in res.final}
        items, cites = [], {}
        for k, it in enumerate(res.context.get("items", []), 1):
            pl = next((by_chunk[ch] for ch in it["children"] if ch in by_chunk), {})
            scope = P.scope_label(pl.get("khoa_tu"), pl.get("khoa_den"))
            c = it["citation"]
            items.append({"text": it["text"], "scope": scope, "doc_id": c["doc_id"], "khoa": (pl.get("khoa_tu"), pl.get("khoa_den")),
                          "page_start": c["page_start"], "page_end": c["page_end"], "doc_type": pl.get("doc_type"),
                          "date": pl.get("issued_date") or pl.get("posted_date")})
            cites[k] = {"doc_id": c["doc_id"], "breadcrumb": c["breadcrumb"], "page_start": c["page_start"], "page_end": c["page_end"],
                        "source_url": c["source_url"], "scope": scope, "excerpt": _excerpt(it["text"])}
        return items, cites

    def gate_reason(self, res) -> str | None:
        """(b) Cổng độ liên quan: dưới ngưỡng thì từ chối. Ngưỡng null hoặc chỉ số không có (mode không có dense/rerank) = bỏ qua."""
        rf = self.cfg.get("refusal") or {}
        if rf.get("min_dense_cosine") is not None and res.max_dense_cosine is not None and res.max_dense_cosine < rf["min_dense_cosine"]:
            return "low_score"
        if rf.get("min_rerank_logit") is not None and res.max_rerank_logit is not None and res.max_rerank_logit < rf["min_rerank_logit"]:
            return "low_score"
        return None

    def plan(self, query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None) -> Plan:
        """Các bước retrieval -> (b) cổng độ liên quan -> (c) đa phiên bản. Không gọi LLM."""
        rcfg = self.cfg.get("retrieval") or {}
        res = self.retriever.retrieve(query, config or rcfg.get("config", "c2"), mode or rcfg.get("mode", "hybrid"), user_ctx)
        summary = summarize_retrieval(res)
        items, cites = self._items(res)
        rf = self.cfg.get("refusal") or {}
        checks = {"relevance_gate": {"max_dense_cosine": res.max_dense_cosine, "max_bm25": res.max_bm25, "max_rerank_logit": res.max_rerank_logit,
                                     "min_dense_cosine": rf.get("min_dense_cosine"), "min_rerank_logit": rf.get("min_rerank_logit")}}
        if not items:
            return Plan(res, summary, items, cites, "refuse_no_results", checks=checks)
        if self.gate_reason(res):
            return Plan(res, summary, items, cites, "refuse_low_score", checks=checks)

        multi = top_doc = False
        versions: list = []
        if res.parsed_query.khoa is None:  # câu hỏi và user_ctx đều không có khóa
            versions = G.detect_versions([c["payload"] for c in res.final], top=int(self.cfg.get("version_top_n", 5)))
            if versions:
                labels = [P.scope_label(v["khoa_tu"], v["khoa_den"]) for v in versions]
                vmode = self.cfg.get("multi_version", "llm_decide")
                if vmode == "llm_decide" and not P.get_prompt(self.cfg["prompt_version"]).get("version_decision"):
                    vmode = "ask_clarify"  # prompt phiên bản này chưa có khối quyết định
                checks["versions"] = {"detected": True, "scopes": labels, "behavior": vmode}
                if vmode == "ask_clarify":
                    return Plan(res, summary, items, cites, "ask_clarify", versions=versions, checks=checks)
                if vmode == "llm_decide":
                    return Plan(res, summary, items, cites, "generate", decide_versions=True, versions=versions, checks=checks)
                multi = True
            else:
                checks["versions"] = {"detected": False}
                # các văn bản KHÁC NHAU chỉ khác khóa (vd học phí K38 / K39): không hỏi lại, giữ văn bản điểm cao nhất, nêu rõ phạm vi khóa
                if len({i["khoa"] for i in items}) >= 2:
                    top_id = items[0]["doc_id"]
                    keep = [(i, c) for (i, c) in zip(items, cites.values()) if i["doc_id"] == top_id]
                    items = [i for i, _ in keep]
                    cites = {n: c for n, (_, c) in enumerate(keep, 1)}
                    top_doc = True
                    checks["versions"]["restricted_to_top_doc"] = top_id
        return Plan(res, summary, items, cites, "generate", multi=multi, top_doc=top_doc, versions=versions, checks=checks)

    # ---------------------------------------------------------------- luồng chính
    def answer(self, query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None) -> AnswerResult:
        t_all = time.perf_counter()
        cfg, base = self.cfg, self._base(query)
        timings: dict[str, float] = {}
        calls: list = []

        # (a) Chặn câu hỏi thông tin cá nhân của một người cụ thể: không retrieval, không LLM
        if (cfg.get("personal_info") or {}).get("enabled", True):
            personal, why = G.is_personal_query(query)
            if personal:
                timings["total"] = round(time.perf_counter() - t_all, 4)
                return AnswerResult(answer=cfg["personal_info"]["message"], behavior="refuse", reason="personal_info",
                                    checks={"personal_info": why}, usage=self._usage([]), timings=timings, **base)

        # retrieval + (b) cổng độ liên quan + (c) đa phiên bản
        t = time.perf_counter()
        pl = self.plan(query, user_ctx, config, mode)
        timings["retrieve"] = round(time.perf_counter() - t, 4)
        res, summary, items, cites, checks = pl.res, pl.summary, pl.items, pl.cites, pl.checks

        def refuse(msg: str, reason: str, followup=None, behavior="refuse") -> AnswerResult:
            timings["total"] = round(time.perf_counter() - t_all, 4)
            return AnswerResult(answer=msg, behavior=behavior, reason=reason, citations=cites if reason == "citation_failed" else {},
                                checks=checks, retrieval=summary, usage=self._usage(calls), timings=timings, followup=followup, **base)

        if pl.decision == "refuse_no_results":
            return refuse(P.MSG_NO_RESULTS.format(contact=self.contact_for(query)), "no_results")
        if pl.decision == "refuse_low_score":
            return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "low_score")
        if pl.decision == "ask_clarify":
            labels = checks["versions"]["scopes"]
            return refuse(f"{P.MSG_ASK_KHOA} (Có các phiên bản áp dụng cho: {'; '.join(labels)}.)", "need_khoa",
                          followup={"type": "khoa", "options": labels}, behavior="ask_clarify")
        multi = pl.multi

        # (d) Sinh câu trả lời có đánh số [1]..[n]
        messages = P.build_messages(base["prompt_version"], query, items, user_ctx, multi_version=multi, top_doc=pl.top_doc,
                                   decide_versions=pl.decide_versions)
        pp = P.get_prompt(base["prompt_version"])
        context_text = "\n".join(f"{P.header(i, pp.get('pages', False), pp.get('meta', False))}\n{i['text']}" for i in items)  # gồm tiêu đề (khóa, ngày, trang) đã đưa vào prompt
        t = time.perf_counter()
        r = self.llm.chat(messages, base["prompt_version"])
        calls.append(r)
        text = r.text

        # nhiều phiên bản theo khóa: LLM trả về nhãn hành vi ở dòng đầu
        if pl.decide_versions:
            label, rest = G.parse_behavior_label(text)
            checks["version_decision"] = {"label": label or "unparsed"}
            timings["generate"] = round(time.perf_counter() - t, 4)
            if label == "not_found":
                return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")
            if label != "same":  # KHÁC_THEO_KHÓA, hoặc không đọc được nhãn (không đoán): hỏi lại khóa, liệt kê các phiên bản
                labels = checks["versions"]["scopes"]
                return refuse(f"{P.MSG_ASK_KHOA} (Có các phiên bản áp dụng cho: {'; '.join(labels)}.)", "need_khoa",
                              followup={"type": "khoa", "options": labels}, behavior="ask_clarify")
            text = rest  # GIỐNG_NHAU: phần sau dòng nhãn là câu trả lời; đi tiếp hậu kiểm như bình thường

        # model tự nói không tìm thấy (không trích dẫn) -> từ chối, không coi là lỗi hậu kiểm
        body_only = G.split_sources(text)[0]  # mô hình thường vẫn ghi mục "Nguồn" khi nói không tìm thấy: chỉ xét phần nội dung
        if not G.extract_citations(body_only) and any(m in body_only.lower()[:240] for m in P.MSG_MODEL_NOT_FOUND_MARKERS):
            timings["generate"] = round(time.perf_counter() - t, 4)
            checks["model_refusal"] = True
            return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")

        # Hậu kiểm + sinh lại tối đa max_regenerations lần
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
            if pl.decide_versions:  # prompt vẫn có khối quyết định: bỏ dòng nhãn nếu mô hình viết lại nó
                lbl, rest = G.parse_behavior_label(text)
                if lbl == "not_found":
                    checks["version_decision"] = {"label": lbl, "after_regeneration": True}
                    return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")
                if lbl == "different":
                    labels = checks["versions"]["scopes"]
                    checks["version_decision"] = {"label": lbl, "after_regeneration": True}
                    return refuse(f"{P.MSG_ASK_KHOA} (Có các phiên bản áp dụng cho: {'; '.join(labels)}.)", "need_khoa",
                                  followup={"type": "khoa", "options": labels}, behavior="ask_clarify")
                if lbl == "same":
                    text = rest
        timings["generate"] = round(sum(c.seconds for c in calls), 4)
        checks["regenerations"] = regens
        checks["citations"] = cit
        checks["numbers"] = {"unsupported_numbers": bad["numbers"], "unsupported_codes": bad["codes"], "dropped_sentences": 0}

        def uncertain() -> AnswerResult:
            src = "\n".join(f"[{k}] {c['breadcrumb']} (trang {c['page_start']}-{c['page_end']})" for k, c in cites.items())
            return refuse(P.MSG_UNCERTAIN.format(contact=self.contact_for(query)) + "\n" + src, "citation_failed")

        if not cit["ok"]:  # vẫn không đạt sau khi sinh lại: không chắc chắn, kèm danh sách nguồn
            return uncertain()
        if bad["numbers"] or bad["codes"]:  # vẫn còn số không có căn cứ: bỏ câu chứa số đó và ghi chú
            text, dropped = G.drop_unsupported_sentences(text, bad)
            checks["numbers"]["dropped_sentences"] = dropped
            checks["citations"] = G.check_citations(text, n)
            if not checks["citations"]["ok"]:
                return uncertain()
            text = text + "\n\n" + P.NOTE_DROPPED

        timings["total"] = round(time.perf_counter() - t_all, 4)
        return AnswerResult(answer=text, behavior="multi_version" if multi else "answer", reason=None, citations=cites, checks=checks,
                            retrieval=summary, usage=self._usage(calls), timings=timings, **base)

    # ---------------------------------------------------------------- dry-run chi phí
    def estimate(self, questions: list[str], user_ctx: dict | None = None, out_tokens: tuple[int, int] = (150, 450)) -> list[dict]:
        """Không gọi LLM: chạy retrieval + các bước (a)–(c), dựng prompt, đếm token đầu vào (tiktoken cl100k_base), ước tính chi phí."""
        from rag.embedding.openai_embedder import count_tokens
        rows = []
        for q in questions:
            if (self.cfg.get("personal_info") or {}).get("enabled", True) and G.is_personal_query(q)[0]:
                rows.append({"question": q, "behavior": "refuse (chặn sớm)", "decision": "personal", "input_tokens": 0, "calls": 0})
                continue
            pl = self.plan(q, user_ctx)
            gen = pl.decision == "generate"
            tin = 0
            if gen:
                msgs = P.build_messages(self.cfg["prompt_version"], q, pl.items, user_ctx, multi_version=pl.multi, top_doc=pl.top_doc,
                                       decide_versions=pl.decide_versions)
                tin = sum(count_tokens([m["content"] for m in msgs]))
            lo, hi = out_tokens
            rows.append({"question": q, "decision": pl.decision, "behavior": "gọi LLM" if gen else {"ask_clarify": "hỏi lại khóa"}.get(pl.decision, "từ chối"),
                         "input_tokens": tin, "calls": 1 if gen else 0, "out_low": lo if gen else 0,
                         "out_high": min(hi, self.cfg.get("max_output_tokens", 600)) if gen else 0,
                         "max_dense_cosine": pl.res.max_dense_cosine, "max_bm25": pl.res.max_bm25, "n_context": len(pl.items),
                         "versions": [P.scope_label(v["khoa_tu"], v["khoa_den"]) for v in pl.versions], "top_doc": pl.top_doc})
        return rows


_default: Pipeline | None = None


def answer(query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None) -> AnswerResult:
    global _default
    if _default is None:
        _default = Pipeline()
    return _default.answer(query, user_ctx, config, mode)
