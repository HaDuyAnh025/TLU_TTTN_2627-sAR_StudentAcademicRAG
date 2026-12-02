"""Luồng trả lời: (a) chặn câu hỏi cá nhân -> (b) cổng độ liên quan -> (c) phát hiện đa phiên bản -> (d) sinh câu trả lời có trích dẫn + hậu kiểm.

    answer(query, user_ctx=None) -> AnswerResult

Mọi tham số (mô hình, ngưỡng, hành vi đa phiên bản, retrieval mặc định) đọc từ configs/llm.yaml và configs/retrieval.yaml.
Cổng độ liên quan dùng max_dense_cosine / max_rerank_logit (KHÔNG dùng điểm RRF); ngưỡng null = tắt.
Retriever và LLM được inject để test không cần mạng.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rag.generation import guardrails as G
from rag.generation import prompts as P
from rag.generation import versions as V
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
            "filters": res.filters, "bac_source": getattr(res, "bac_source", "default"), "max_dense_cosine": res.max_dense_cosine, "max_bm25": res.max_bm25,
            "max_rerank_logit": res.max_rerank_logit, "max_rerank_score": res.max_rerank_score,
            "top": [{"chunk_id": c["chunk_id"], "doc_id": c["payload"]["doc_id"], "score": round(float(c["final_score"]), 4),
                     "khoa": [c["payload"].get("khoa_tu"), c["payload"].get("khoa_den")]} for c in res.final],
            "n_context": len(res.context.get("items", [])), "context_tokens": res.context.get("tokens"), "timings": res.timings}


class Pipeline:
    def __init__(self, cfg: dict | None = None, retriever=None, llm=None, groups: dict | None = None) -> None:
        self.cfg = cfg or llm_config()
        self._retriever, self._llm, self._groups = retriever, llm, groups

    @property
    def groups(self) -> dict:
        """Nhóm phiên bản (configs/version_groups.yaml + doc_meta.yaml); lỗi/thiếu file thì {} (dùng các phiên bản phát hiện từ top-N)."""
        if self._groups is None:
            try:
                self._groups = V.load_groups()
            except Exception:  # noqa: BLE001
                self._groups = {}
        return self._groups

    def _clarify(self, pl: "Plan") -> tuple[str, dict]:
        """Câu hỏi lại khóa: liệt kê ĐỦ các phiên bản còn hiệu lực của nhóm (không chỉ những gì có trong top-N)."""
        opts = V.clarify_options(pl.versions, self.groups)
        labels = [o["label"] for o in opts]
        pl.checks.setdefault("versions", {})["listed"] = labels
        return f"{P.MSG_ASK_KHOA} (Có các phiên bản áp dụng cho: {'; '.join(labels)}.)", {"type": "khoa", "options": labels, "versions": opts}

    def warmup(self) -> dict:
        """Khởi động trước (không tính vào latency đo): pyvi + stopword, tiktoken, Qdrant client + truy vấn BM25 thử, client OpenAI, reranker nếu mode có rerank.
        Không gọi API tính tiền. Trả {bước: giây}; bước lỗi ghi {bước: 'lỗi: ...'}."""
        out: dict = {}

        def step(name, fn):
            t0 = time.perf_counter()
            try:
                fn()
                out[name] = round(time.perf_counter() - t0, 3)
            except Exception as e:  # noqa: BLE001
                out[name] = f"lỗi: {type(e).__name__}"

        def tok():
            from rag.embedding import bm25
            bm25.default_stopwords()
            bm25.tokenize("khởi động hệ thống tra cứu học vụ")
            bm25.query_to_sparse("khởi động")

        def tiktoken_():
            from rag.embedding.openai_embedder import count_tokens
            count_tokens(["khởi động"])

        rcfg = self.cfg.get("retrieval") or {}

        def qdrant():
            self.retriever.client.get_collections()
            self.retriever.retrieve("khởi động", rcfg.get("config", "c2"), "bm25")  # không cần embedding: warm Qdrant + BM25 + ghép context

        step("tokenizer_bm25", tok)
        step("tiktoken", tiktoken_)
        step("qdrant_bm25_query", qdrant)
        if hasattr(self.llm, "_get_client"):
            step("openai_client", self.llm._get_client)
        if "rerank" in str(rcfg.get("mode", "")):
            step("reranker", lambda: self.retriever.reranker)
        out["total"] = round(sum(v for v in out.values() if isinstance(v, float)), 3)
        return out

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
        score_of = {c["chunk_id"]: c.get("final_score") for c in res.final}
        items, cites = [], {}
        for k, it in enumerate(res.context.get("items", []), 1):
            pl = next((by_chunk[ch] for ch in it["children"] if ch in by_chunk), {})
            scope = P.scope_label(pl.get("khoa_tu"), pl.get("khoa_den"))
            c = it["citation"]
            items.append({"text": it["text"], "scope": scope, "doc_id": c["doc_id"], "khoa": (pl.get("khoa_tu"), pl.get("khoa_den")),
                          "page_start": c["page_start"], "page_end": c["page_end"], "doc_type": pl.get("doc_type"),
                          "date": pl.get("issued_date") or pl.get("posted_date")})
            cites[k] = {"doc_id": c["doc_id"], "breadcrumb": c["breadcrumb"], "page_start": c["page_start"], "page_end": c["page_end"],
                        "source_url": c["source_url"], "scope": scope, "excerpt": _excerpt(it["text"]),
                        # thêm cho tầng API (không ảnh hưởng hành vi): chunk, điểm fusion cao nhất của các chunk con, văn bản đầy đủ của mục context
                        "chunk_id": it["children"][0] if it.get("children") else it["id"], "chunk_ids": list(it.get("children") or [it["id"]]),
                        "score": max([s for s in (score_of.get(ch) for ch in it.get("children") or []) if s is not None], default=None),
                        "full_text": it["text"]}
        return items, cites

    def gate_reason(self, res) -> str | None:
        """(b) Cổng độ liên quan: dưới ngưỡng thì từ chối. Ngưỡng null hoặc chỉ số không có (mode không có dense/rerank) = bỏ qua."""
        rf = self.cfg.get("refusal") or {}
        if rf.get("min_dense_cosine") is not None and res.max_dense_cosine is not None and res.max_dense_cosine < rf["min_dense_cosine"]:
            return "low_score"
        if rf.get("min_bm25") is not None and res.max_bm25 is not None and res.max_bm25 < rf["min_bm25"]:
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
                                     "min_dense_cosine": rf.get("min_dense_cosine"), "min_bm25": rf.get("min_bm25"), "min_rerank_logit": rf.get("min_rerank_logit")}}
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
    def answer(self, query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None, on_phase=None) -> AnswerResult:
        """on_phase(tên): gọi khi chuyển giai đoạn (retrieving | deciding | generating | checking); chỉ để báo tiến trình (SSE), không đổi hành vi."""
        res = self._answer(query, user_ctx, config, mode, on_phase)
        self._log_metrics(query, res)
        return res

    def _log_metrics(self, query: str, r: "AnswerResult") -> None:
        """Ghi một dòng metric cho mỗi câu (không lưu nội dung câu hỏi; chỉ băm 12 ký tự đầu) vào cfg["metrics_log"] nếu có."""
        path = self.cfg.get("metrics_log")
        if not path:
            return
        cov = r.checks.get("citation_coverage") or {}
        rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "q_sha": hashlib.sha256(query.encode("utf-8")).hexdigest()[:12], "prompt": r.prompt_version,
               "prompt_sha256": r.prompt_sha256[:12], "behavior": r.behavior, "reason": r.reason, "citation_coverage": cov.get("coverage"),
               "n_items": cov.get("n_items"), "regenerations": r.checks.get("regenerations"), "uncited_numeric": len(r.checks.get("uncited_numeric_items") or []),
               "calls": r.usage.get("calls"), "input_tokens": r.usage.get("input_tokens"), "output_tokens": r.usage.get("output_tokens"),
               "retrieve_s": r.timings.get("retrieve"), "generate_s": r.timings.get("generate"), "total_s": r.timings.get("total")}
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + chr(10))

    def _answer(self, query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None, on_phase=None) -> AnswerResult:
        t_all = time.perf_counter()

        def phase(name: str) -> None:
            if on_phase:
                try:
                    on_phase(name)
                except Exception:  # noqa: BLE001  (lỗi báo tiến trình không được làm hỏng câu trả lời)
                    pass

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
        phase("retrieving")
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
            msg, fu = self._clarify(pl)
            return refuse(msg, "need_khoa", followup=fu, behavior="ask_clarify")
        multi = pl.multi

        # (c') Quyết định đa phiên bản kiểu v5_json_quote: gọi riêng (JSON strict + trích dẫn nguyên văn), rồi mới sinh câu trả lời bình thường
        decide_text = pl.decide_versions
        if pl.decide_versions and cfg.get("version_decision", "v4_text") == "v5_json_quote":
            phase("deciding")
            td = time.perf_counter()
            dr = self.llm.chat(P.build_messages_decision(query, items, user_ctx), "v5_decision", response_format=P.DECISION_V5_SCHEMA,
                               max_tokens=int(cfg.get("version_decision_max_tokens", P.DECISION_V5_MAX_TOKENS)))
            calls.append(dr)
            timings["decision"] = round(time.perf_counter() - td, 4)
            timings["generate"] = timings["decision"]
            d = G.parse_decision_json(dr.text)
            checks["version_decision"] = {"mode": "v5_json_quote", "sha256": P.decision_v5_sha256()[:12], "json": d if d is not None else "invalid"}
            if d is None:  # JSON lỗi hoặc thiếu trường: hỏi lại, không đoán
                msg, fu = self._clarify(pl)
                return refuse(msg, "need_khoa", followup=fu, behavior="ask_clarify")
            if not d["tra_loi_duoc"]:
                return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")
            qm = G.quote_match(d["trich_dan"], [i["text"] for i in items], cfg.get("version_decision_quote_match", "exact"),
                               float(cfg.get("quote_fuzzy_threshold", 90)))
            quote_ok = qm["ok"]
            checks["version_decision"]["quote_ok"] = quote_ok
            checks["version_decision"]["quote_match"] = qm
            if not quote_ok:
                return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "quote_not_in_context")
            if d["khac_theo_khoa"]:
                msg, fu = self._clarify(pl)
                return refuse(msg, "need_khoa", followup=fu, behavior="ask_clarify")
            decide_text = False  # true + false: sinh câu trả lời bình thường (prompt v4)

        # (d) Sinh câu trả lời có đánh số [1]..[n]
        messages = P.build_messages(base["prompt_version"], query, items, user_ctx, multi_version=multi, top_doc=pl.top_doc,
                                   decide_versions=decide_text)
        pp = P.get_prompt(base["prompt_version"])
        context_text = "\n".join(f"{P.header(i, pp.get('pages', False), pp.get('meta', False))}\n{i['text']}" for i in items)  # gồm tiêu đề (khóa, ngày, trang) đã đưa vào prompt
        phase("deciding" if decide_text else "generating")
        t = time.perf_counter()
        r = self.llm.chat(messages, base["prompt_version"])
        calls.append(r)
        text = r.text

        # nhiều phiên bản theo khóa: LLM trả về nhãn hành vi ở dòng đầu
        if decide_text:
            label, rest = G.parse_behavior_label(text)
            checks["version_decision"] = {"label": label or "unparsed"}
            timings["generate"] = round(time.perf_counter() - t, 4)
            if label == "not_found":
                return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")
            if label not in ("same", "answer"):  # KHÁC_THEO_KHÓA, hoặc không đọc được nhãn (không đoán): hỏi lại khóa, liệt kê các phiên bản
                msg, fu = self._clarify(pl)
                return refuse(msg, "need_khoa", followup=fu, behavior="ask_clarify")
            text = rest  # GIỐNG_NHAU (hoặc TRẢ_LỜI): phần sau dòng nhãn là câu trả lời; đi tiếp hậu kiểm như bình thường
        elif pp.get("answer_label"):
            # prompt có nhãn hành vi ở dòng đầu mọi câu trả lời: hành vi không phụ thuộc câu chữ
            label, rest = G.parse_behavior_label(text)
            checks["answer_label"] = label or "unparsed"
            timings["generate"] = round(time.perf_counter() - t, 4)
            if label == "not_found":
                return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")
            if label in ("answer", "same"):
                text = rest

        # model tự nói không tìm thấy (không trích dẫn) -> từ chối, không coi là lỗi hậu kiểm
        body_only = G.split_sources(text)[0]  # mô hình thường vẫn ghi mục "Nguồn" khi nói không tìm thấy: chỉ xét phần nội dung
        if not G.extract_citations(body_only) and any(m in body_only.lower()[:240] for m in P.MSG_MODEL_NOT_FOUND_MARKERS):
            timings["generate"] = round(time.perf_counter() - t, 4)
            checks["model_refusal"] = True
            return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")

        # Hậu kiểm + sinh lại tối đa max_regenerations lần
        phase("checking")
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
            unc = G.uncited_numeric_items(text)  # ý có con số mà không có [k]: sinh lại nếu còn lượt (độ phủ trích dẫn chung chỉ ghi metric)
            if unc and not cit["missing"]:
                problems.append("có ý chứa số liệu nhưng thiếu trích dẫn [k]: " + " | ".join(u[:70] for u in unc[:3]))
            if not problems or regens >= int(cfg.get("max_regenerations", 1)):
                break
            regens += 1
            r = self.llm.chat(messages + [{"role": "assistant", "content": text}, {"role": "user", "content": P.regen_feedback(problems)}],
                              base["prompt_version"])
            calls.append(r)
            text = r.text
            if decide_text or pp.get("answer_label"):  # prompt vẫn có nhãn: xử lý/bỏ dòng nhãn nếu mô hình viết lại nó
                lbl, rest = G.parse_behavior_label(text)
                if lbl == "not_found":
                    checks["regen_label"] = lbl
                    return refuse(P.MSG_LOW_SCORE.format(contact=self.contact_for(query)), "not_in_context")
                if lbl == "different" and decide_text:
                    checks["regen_label"] = lbl
                    msg, fu = self._clarify(pl)
                    return refuse(msg, "need_khoa", followup=fu, behavior="ask_clarify")
                if lbl in ("same", "answer"):
                    text = rest
        timings["generate"] = round(sum(c.seconds for c in calls), 4)
        checks["regenerations"] = regens
        checks["citations"] = cit
        checks["citation_coverage"] = G.citation_coverage(text)  # tỉ lệ ý có [k]: chỉ ghi log/metric, KHÔNG sinh lại
        checks["uncited_numeric_items"] = G.uncited_numeric_items(text)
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


def answer(query: str, user_ctx: dict | None = None, config: str | None = None, mode: str | None = None, on_phase=None) -> AnswerResult:
    global _default
    if _default is None:
        _default = Pipeline()
    return _default.answer(query, user_ctx, config, mode, on_phase)
