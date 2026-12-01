"""RRF phía client (minh bạch, cấu hình được) và khử trùng lặp theo sha256(embed_text).
Ghi chú: Qdrant có fusion RRF sẵn (Prefetch + FusionQuery); có thể so sánh với bản này ở bước đánh giá."""
from __future__ import annotations

import hashlib


def rrf(rankings: dict[str, list[str]], rrf_k: int = 60) -> list[tuple[str, float]]:
    """rankings: {tên retriever: [id theo thứ hạng 1..n]}. score = sum 1/(rrf_k + rank). Trả [(id, score)] giảm dần (hòa: id xuất hiện sớm hơn)."""
    score: dict[str, float] = {}
    first: dict[str, int] = {}
    for lst in rankings.values():
        for rank, pid in enumerate(lst, 1):
            score[pid] = score.get(pid, 0.0) + 1.0 / (rrf_k + rank)
            first.setdefault(pid, len(first))
    return sorted(score.items(), key=lambda x: (-x[1], first[x[0]]))


def text_key(embed_text: str) -> str:
    return hashlib.sha256(embed_text.encode("utf-8")).hexdigest()


def dedup(cands: list[dict]) -> tuple[list[dict], list[dict]]:
    """cands đã xếp hạng (tốt nhất trước). Giữ bản đầu tiên của mỗi embed_text giống hệt nhau.
    Trả (danh sách đã khử trùng, [{kept: chunk_id, dropped: [chunk_id...]}])."""
    kept: dict[str, dict] = {}
    dropped: dict[str, list[str]] = {}
    for c in cands:
        k = text_key(c["payload"]["embed_text"])
        if k in kept:
            dropped.setdefault(k, []).append(c["chunk_id"])
        else:
            kept[k] = c
    dups = [{"kept": kept[k]["chunk_id"], "dropped": v} for k, v in dropped.items()]
    return list(kept.values()), dups


def fuse_with_rerank(pool: list[dict], rerank_scores: list[float], pq, w: float, struct_bonus: float, k: int = 60) -> list[dict]:
    """Kết hợp điểm cho mode hybrid_rerank_fused.

    pool: ứng viên sau RRF + khử trùng lặp, THEO THỨ TỰ RRF (rank_rrf = vị trí + 1); rerank_scores song song với pool.

        rank_rerank = hạng theo điểm rerank (giảm dần, 1 = tốt nhất)
        rank_score(r) = 1 / (k + r)                       (k = 60)
        final = w * rank_score(rank_rerank) + (1 - w) * rank_score(rank_rrf) + struct_bonus * n_match

    n_match = số thuộc tính (học kỳ, năm học, mã học phần, khóa) đã trích từ câu hỏi mà tiêu đề tài liệu (title/doc_heading) chứa đúng.
    Trả danh sách mới (đã gắn rerank, rank_rerank, rank_rrf, n_match, struct, fused) xếp theo final giảm dần.
    """
    from rag.retrieval.structure import title_matches
    order = sorted(range(len(pool)), key=lambda i: -rerank_scores[i])
    rank_rerank = {i: r for r, i in enumerate(order, 1)}
    out = []
    for i, c in enumerate(pool):
        hit = title_matches(c["payload"], pq)
        final = w / (k + rank_rerank[i]) + (1 - w) / (k + i + 1) + struct_bonus * len(hit)
        out.append({**c, "rerank": rerank_scores[i], "rank_rerank": rank_rerank[i], "rank_rrf": i + 1, "struct": hit, "n_match": len(hit), "fused": final})
    return sorted(out, key=lambda c: -c["fused"])


def _minmax(scores: dict) -> dict:
    if not scores:
        return {}
    lo, hi = min(scores.values()), max(scores.values())
    return {k: ((v - lo) / (hi - lo) if hi > lo else 1.0) for k, v in scores.items()}


def linear_fusion(by_id: dict, branch_scores: dict, alpha: float) -> list[dict]:
    """score = alpha*norm(dense) + (1-alpha)*norm(bm25); min-max theo từng nhánh trên tập ứng viên của CÂU HỎI NÀY; chunk vắng ở một nhánh = 0 cho nhánh đó.
    Hòa điểm: thứ tự xuất hiện (dense trước, rồi bm25). Trả list chunk (có khóa 'linear') giảm dần."""
    nd, nb = _minmax(branch_scores.get("dense", {})), _minmax(branch_scores.get("bm25", {}))
    first = {pid: i for i, pid in enumerate(by_id)}
    out = [{**c, "linear": alpha * nd.get(pid, 0.0) + (1 - alpha) * nb.get(pid, 0.0)} for pid, c in by_id.items()]
    out.sort(key=lambda c: (-c["linear"], first[c["point_id"]]))
    return out


def mmr_select(qvec, vecs: list, rel_scores: list, lam: float, k: int, relevance: str = "rrf") -> list[int]:
    """Chọn lặp k chỉ số theo MMR = lam*rel(d) - (1-lam)*max cos(d, d_đã_chọn) (cosine trên dense_small).
    relevance="rrf": rel = điểm RRF min-max về [0,1] (lam=1 => đúng thứ tự hybrid RRF); relevance="cosine": rel = cos(q, d)."""
    import numpy as np
    if not vecs:
        return []
    V = np.asarray(vecs, dtype=float)
    V = V / np.maximum(np.linalg.norm(V, axis=1, keepdims=True), 1e-12)
    if relevance == "cosine":
        q = np.asarray(qvec, dtype=float)
        rel = V @ (q / max(np.linalg.norm(q), 1e-12))
    else:
        s = np.asarray(rel_scores, dtype=float)
        rel = (s - s.min()) / (s.max() - s.min()) if s.max() > s.min() else np.ones_like(s)
    S = V @ V.T
    chosen: list[int] = []
    rest = list(range(len(vecs)))
    while rest and len(chosen) < k:
        def val(i):
            return lam * rel[i] - (1 - lam) * max((S[i, j] for j in chosen), default=0.0)
        best = max(rest, key=lambda i: (val(i), -i))   # hòa: chỉ số nhỏ (hạng RRF cao) trước
        chosen.append(best)
        rest.remove(best)
    return chosen
