"""Điều phối retrieval: parse -> lọc -> dense/bm25 -> RRF -> khử trùng lặp -> rerank -> top_k -> context.

retrieve(query, config="c2", mode="hybrid_rerank", user_ctx=None) -> RetrievalResult
mode: dense | bm25 | hybrid | hybrid_rerank | hybrid_rerank_fused (xem fusion.fuse_with_rerank) | hybrid_linear | hybrid_mmr (fusion.linear_fusion / mmr_select). CHƯA gọi LLM sinh câu trả lời.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

from rag.embedding.bm25 import query_to_sparse
from rag.embedding.qdrant_store import connect
from rag.embedding.settings import embedding_config
from rag.retrieval import context as ctxmod
from rag.retrieval.dense import QueryEmbedder, search_dense
from rag.retrieval.filters import build_filters
from rag.retrieval.time_anchor import boost as time_boost
from rag.retrieval.fusion import dedup, fuse_with_rerank, linear_fusion, mmr_select, rrf
from rag.retrieval.query_parser import ParsedQuery, parse_query
from rag.retrieval.reranker import get_reranker, sigmoid
from rag.retrieval.settings import retrieval_config
from rag.retrieval.sparse import search_sparse

MODES = ("dense", "bm25", "hybrid", "hybrid_rerank", "hybrid_rerank_fused", "hybrid_linear", "hybrid_mmr")   # hybrid_linear / hybrid_mmr: ablation Tuần 4
RERANK_MODES = ("hybrid_rerank", "hybrid_rerank_fused")


@dataclass
class RetrievalResult:
    query: str
    config: str
    mode: str
    parsed_query: ParsedQuery
    filters: dict
    candidates: dict[str, list[dict]] = field(default_factory=dict)   # giai đoạn -> [{rank, chunk_id, score, breadcrumb, ...}]
    final: list[dict] = field(default_factory=list)                   # top_k (đầy đủ payload)
    context: dict = field(default_factory=dict)
    max_rerank_score: float | None = None                             # sigmoid(logit) cao nhất
    max_rerank_logit: float | None = None                             # logit thô cao nhất (trước sigmoid); CHƯA đặt ngưỡng từ chối
    max_dense_cosine: float | None = None                             # cosine cao nhất trong truy vấn dense (None nếu mode không có dense)
    max_bm25: float | None = None                                     # điểm BM25 cao nhất trong truy vấn BM25 (None nếu mode không có BM25)
    bac_source: str = "default"                                       # nguồn của bộ lọc bậc: query | user_ctx | default
    n_docs_top5: int | None = None                                    # số doc_id khác nhau trong top-5 (chỉ số đa dạng)
    n_query_terms: int | None = None                                  # số term BM25 khác nhau của truy vấn chính (cổng g2)
    params: dict = field(default_factory=dict)                        # tham số ablation đã dùng (alpha, mmr_lambda, reranker, ...)
    duplicates: list[dict] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)           # giây

    def to_dict(self) -> dict:
        d = asdict(self)
        for f in d["final"]:
            f["payload"] = {k: v for k, v in f["payload"].items() if k not in ("embed_text", "content")}
        return d


def _cand(p) -> dict:
    return {"point_id": str(p.id), "chunk_id": p.payload["chunk_id"], "score": float(p.score), "payload": p.payload}


def _row(rank: int, c: dict, score_key: str = "score") -> dict:
    return {"rank": rank, "chunk_id": c["chunk_id"], "score": round(float(c[score_key]), 4), "doc_id": c["payload"]["doc_id"],
            "khoa": [c["payload"].get("khoa_tu"), c["payload"].get("khoa_den")], "breadcrumb": ctxmod.breadcrumb(c["payload"]["embed_text"])}


class Retriever:
    def __init__(self, cfg: dict | None = None, rcfg: dict | None = None, client=None, embedder=None, reranker=None) -> None:
        self.cfg, self.rcfg = cfg or embedding_config(), rcfg or retrieval_config()
        self.client = client or connect(self.cfg["qdrant"]["url"])
        self._embedder, self._reranker = embedder, reranker

    @property
    def embedder(self):
        if self._embedder is None:
            self._embedder = QueryEmbedder(self.cfg)
        return self._embedder

    @property
    def reranker(self):
        if self._reranker is None:
            self._reranker = get_reranker(self.rcfg)
        return self._reranker

    def reranker_for(self, kind: str | None, max_length: int | None = None):
        """kind None = reranker mặc định/đã inject; bge_onnx | ms_marco_minilm | minilm_biencoder = ablation Tuần 4 (nạp một lần mỗi kind)."""
        return self.reranker if kind is None else get_reranker(self.rcfg, kind, max_length)

    @reranker.setter
    def reranker(self, value) -> None:
        self._reranker = value

    def first_stage(self, query: str, config: str, mode: str, user_ctx: dict | None, params: dict | None = None):
        """parse -> lọc -> truy xuất -> (RRF) -> khử trùng lặp. Trả (res, ranked, score_key, timings); chưa rerank."""
        r, name = self.rcfg, self.cfg["qdrant"]["collections"][config]
        tm: dict[str, float] = {}
        pq = parse_query(query, user_ctx)
        flt, applied = build_filters(pq, r["default_filters"])
        res = RetrievalResult(query=query, config=config, mode=mode, parsed_query=pq, filters=applied, bac_source=pq.bac_source)
        params = params or {}
        k = int((r.get("linear") or {}).get("k", 50)) if mode == "hybrid_linear" else r["k_candidates"]
        qvec = None
        branch_scores: dict[str, dict[str, float]] = {}
        by_id: dict[str, dict] = {}
        lists: dict[str, list[str]] = {}
        if mode in ("dense", "hybrid", "hybrid_linear", "hybrid_mmr", *RERANK_MODES):
            t = time.perf_counter()
            vec = self.embedder.embed(pq.text)
            tm["embed"] = time.perf_counter() - t
            t = time.perf_counter()
            qvec = vec
            hits = [_cand(p) for p in search_dense(self.client, name, vec, flt, k)]
            tm["dense"] = time.perf_counter() - t
            lists["dense"] = [h["point_id"] for h in hits]
            branch_scores["dense"] = {h["point_id"]: h["score"] for h in hits}
            res.max_dense_cosine = max((h["score"] for h in hits), default=None)
            by_id.update({h["point_id"]: h for h in hits})
            res.candidates["dense"] = [_row(i, h) for i, h in enumerate(hits, 1)]
        if mode in ("bm25", "hybrid", "hybrid_linear", "hybrid_mmr", *RERANK_MODES):
            t = time.perf_counter()
            hits = [_cand(p) for p in search_sparse(self.client, name, pq.text, flt, k)]
            tm["sparse"] = time.perf_counter() - t
            lists["bm25"] = [h["point_id"] for h in hits]
            branch_scores["bm25"] = {h["point_id"]: h["score"] for h in hits}
            res.max_bm25 = max((h["score"] for h in hits), default=None)
            by_id.update({h["point_id"]: h for h in hits})
            res.candidates["bm25"] = [_row(i, h) for i, h in enumerate(hits, 1)]
            res.n_query_terms = len(query_to_sparse(pq.text).indices)
        if mode in ("hybrid", *RERANK_MODES):
            # multi-query (v2 b2): truy hồi thêm bằng câu khác với CÙNG bộ lọc (từ truy vấn chính), gộp chung vào RRF.
            # max_dense_cosine / max_bm25 (cổng từ chối) vẫn chỉ tính trên truy vấn chính.
            for i, extra in enumerate(params.get("extra_queries") or [], 2):
                t = time.perf_counter()
                for branch, found in (("dense", search_dense(self.client, name, self.embedder.embed(extra), flt, k)),
                                      ("bm25", search_sparse(self.client, name, extra, flt, k))):
                    hits = [_cand(p) for p in found]
                    lists[f"{branch}_{i}"] = [h["point_id"] for h in hits]
                    for h in hits:
                        by_id.setdefault(h["point_id"], h)
                    res.candidates[f"{branch}_{i}"] = [_row(n, h) for n, h in enumerate(hits, 1)]
                res.params["n_queries"] = i
                tm[f"query_{i}"] = time.perf_counter() - t
        t = time.perf_counter()
        if mode == "hybrid_linear":
            alpha = float(params.get("alpha", (r.get("linear") or {}).get("alpha", 0.5)))
            res.params["alpha"] = alpha
            ranked = linear_fusion(by_id, branch_scores, alpha)
            key = "linear"
            res.candidates["linear"] = [_row(i, c, "linear") for i, c in enumerate(ranked, 1)]
        elif mode in ("hybrid", "hybrid_mmr", *RERANK_MODES):
            ranked = [{**by_id[pid], "rrf": s} for pid, s in rrf(lists, r["rrf_k"])]
            tb = r.get("time_boost") or {}
            if tb.get("enabled") and pq.time_anchors:  # boost (không lọc cứng): nhân điểm RRF của chunk có tiêu đề/ngày văn bản khớp mốc thời gian
                ranked, n_boost = time_boost(ranked, pq.time_anchors, float(tb.get("factor", 1.2)))
                res.filters["time_boost"] = {"factor": tb.get("factor", 1.2), "n_chunks": n_boost, "anchors": pq.time_anchors}
            key = "rrf"
            res.candidates["rrf"] = [_row(i, c, "rrf") for i, c in enumerate(ranked, 1)]
        else:
            ranked, key = [by_id[pid] for pid in next(iter(lists.values()))], "score"
        ranked, res.duplicates = dedup(ranked)  # trước rerank: embed_text giống hệt chỉ giữ bản xếp hạng cao nhất
        if mode == "hybrid_mmr":
            mm = r.get("mmr") or {}
            lam = float(params.get("mmr_lambda", mm.get("lambda", 0.7)))
            pool_n = int(params.get("mmr_pool", mm.get("pool", 30)))
            rel = params.get("mmr_relevance", mm.get("relevance", "rrf"))
            res.params.update({"mmr_lambda": lam, "mmr_pool": pool_n, "mmr_relevance": rel})
            pool = ranked[:pool_n]
            pts = self.client.retrieve(name, ids=[c["point_id"] for c in pool], with_vectors=["dense_small"], with_payload=False)
            vecs = {str(p.id): (p.vector["dense_small"] if isinstance(p.vector, dict) else p.vector) for p in pts}
            pool = [c for c in pool if c["point_id"] in vecs]
            order = mmr_select(qvec, [vecs[c["point_id"]] for c in pool], [c["rrf"] for c in pool], lam, int(r["top_k"]), rel)
            chosen = [pool[i] for i in order]
            ids = {c["chunk_id"] for c in chosen}
            ranked = chosen + [c for c in ranked if c["chunk_id"] not in ids]
            ranked = [{**c, "mmr": float(len(ranked) - n)} for n, c in enumerate(ranked)]   # điểm giảm dần theo thứ hạng MMR
            key = "mmr"
            res.candidates["mmr"] = [_row(i, c, "mmr") for i, c in enumerate(ranked, 1)]
        tm["fusion"] = time.perf_counter() - t
        return res, ranked, key, tm

    def retrieve(self, query: str, config: str = "c2", mode: str = "hybrid_rerank", user_ctx: dict | None = None, params: dict | None = None) -> RetrievalResult:
        """params (ablation, tùy chọn): alpha (hybrid_linear); mmr_lambda, mmr_pool, mmr_relevance (hybrid_mmr);
        reranker (bge_onnx | ms_marco_minilm | minilm_biencoder), n_rerank, max_length (mode có rerank)."""
        if mode not in MODES:
            raise ValueError(f"mode phải thuộc {MODES}")
        r = self.rcfg
        params = params or {}
        res, ranked, key, tm = self.first_stage(query, config, mode, user_ctx, params)
        pq = res.parsed_query
        if mode in RERANK_MODES:
            t = time.perf_counter()
            n_rr = int(params.get("n_rerank", r["n_rerank"]))
            pool = ranked[:n_rr]
            texts = [c["payload"]["embed_text"] for c in pool]
            rr = self.reranker_for(params.get("reranker"), params.get("max_length"))
            if params.get("reranker"):
                res.params.update({"reranker": params["reranker"], "n_rerank": n_rr, "max_length": params.get("max_length") or 256})
            if hasattr(rr, "score_logits"):
                logits = rr.score_logits(pq.text, texts)
                probs = [sigmoid(x) for x in logits]
            else:  # reranker giả chỉ có score()
                probs = rr.score(pq.text, texts)
                logits = [None] * len(probs)
            if mode == "hybrid_rerank":
                for c, s, lg in zip(pool, probs, logits):
                    c["rerank"], c["rerank_logit"] = s, lg
                pool.sort(key=lambda c: -c["rerank"])
                key = "rerank"
            else:
                lg_by = {c["chunk_id"]: lg for c, lg in zip(pool, logits)}
                pool = fuse_with_rerank(pool, probs, pq, r.get("fusion_w", 0.7), r.get("struct_bonus", 0.003), 60)
                for c in pool:
                    c["rerank_logit"] = lg_by[c["chunk_id"]]
                key = "fused"
            tm["rerank"] = time.perf_counter() - t
            res.candidates["rerank"] = [_row(i, c, "rerank") for i, c in enumerate(sorted(pool, key=lambda c: -c["rerank"]), 1)]
            top = max(pool, key=lambda c: c["rerank"]) if pool else None
            res.max_rerank_score = top["rerank"] if top else None
            res.max_rerank_logit = top.get("rerank_logit") if top else None
            ranked = pool
        res.candidates["ranked"] = [_row(i, c, key) for i, c in enumerate(ranked, 1)]  # thứ hạng cuối của chế độ này (sau khử trùng lặp)
        res.final = [{**c, "final_score": c[key]} for c in ranked[: r["top_k"]]]
        res.n_docs_top5 = len({c["payload"]["doc_id"] for c in ranked[:5]})
        t = time.perf_counter()
        res.context = ctxmod.build_context(res.final, config, r["context_budget_tokens"], r.get("min_truncate_tokens", 100),
                                           self.cfg["qdrant"]["parents_path"])
        tm["context"] = time.perf_counter() - t
        res.timings = {k_: round(v, 4) for k_, v in tm.items()}
        return res


_default: Retriever | None = None


def retrieve(query: str, config: str = "c2", mode: str = "hybrid_rerank", user_ctx: dict | None = None, params: dict | None = None) -> RetrievalResult:
    global _default
    if _default is None:
        _default = Retriever()
    return _default.retrieve(query, config, mode, user_ctx, params)
