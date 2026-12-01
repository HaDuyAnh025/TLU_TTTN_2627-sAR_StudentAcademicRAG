"""Ablation Tuần 4: hybrid_linear, hybrid_mmr, reranker theo model. Không đổi mặc định (hybrid RRF)."""
import numpy as np
import pytest

from rag.retrieval import fusion as F
from rag.retrieval import reranker as RR
from rag.retrieval import retriever as RT
from tests.test_retrieval import chunk, make_retriever

CS = [chunk("a::1", "học phí học lại là 650.000 đồng", doc="d1"),
      chunk("b::1", "học phí tín chỉ học lại mỗi tín chỉ", doc="d2"),
      chunk("c::1", "điều kiện tốt nghiệp của sinh viên", doc="d3"),
      chunk("d::1", "học phí hệ chính quy năm học", doc="d4"),
      chunk("e::1", "lịch thi học kỳ I năm học", doc="d5"),
      chunk("f::1", "học lại là phải đăng ký", doc="d6")]
Q = "học phí học lại"


def ids(res):
    return [c["chunk_id"] for c in res.final]


def ranked_ids(res):
    return [r["chunk_id"] for r in res.candidates["ranked"]]


def test_modes_registered_and_default_unchanged():
    assert {"hybrid_linear", "hybrid_mmr"} <= set(RT.MODES)
    from rag.retrieval.settings import retrieval_config
    c = retrieval_config()
    assert c["default_filters"] and "time_boost" in c and c["linear"]["k"] == 50 and c["mmr"]["pool"] == 30


def test_linear_alpha_one_is_dense_and_alpha_zero_is_bm25(tmp_path):
    rt = make_retriever(CS, tmp_path)
    dense, bm = rt.retrieve(Q, "c2", "dense"), rt.retrieve(Q, "c2", "bm25")
    a1 = rt.retrieve(Q, "c2", "hybrid_linear", params={"alpha": 1.0})
    a0 = rt.retrieve(Q, "c2", "hybrid_linear", params={"alpha": 0.0})
    assert ids(a1) == ids(dense) and ids(a0) == ids(bm)
    assert a1.params["alpha"] == 1.0 and a0.max_dense_cosine is not None and a0.max_bm25 is not None


def test_linear_fusion_math_minmax_and_missing_branch_zero():
    by_id = {"x": {"point_id": "x"}, "y": {"point_id": "y"}, "z": {"point_id": "z"}}
    out = F.linear_fusion(by_id, {"dense": {"x": 0.9, "y": 0.5}, "bm25": {"y": 10.0, "z": 2.0}}, 0.5)
    sc = {c["point_id"]: c["linear"] for c in out}
    assert sc["x"] == pytest.approx(0.5 * 1.0) and sc["y"] == pytest.approx(0.5 * 0.0 + 0.5 * 1.0) and sc["z"] == pytest.approx(0.0)  # z chỉ có ở bm25 và là min -> 0; thiếu dense = 0


def test_mmr_lambda_one_equals_hybrid_topk(tmp_path):
    rt = make_retriever(CS, tmp_path)
    hy = rt.retrieve(Q, "c2", "hybrid")
    m1 = rt.retrieve(Q, "c2", "hybrid_mmr", params={"mmr_lambda": 1.0})
    assert ids(m1) == ids(hy) and m1.params["mmr_lambda"] == 1.0
    assert m1.n_docs_top5 == hy.n_docs_top5 and 1 <= m1.n_docs_top5 <= 5


def test_mmr_select_prefers_diverse_when_lambda_low():
    v = [[1, 0, 0], [0.99, 0.1, 0], [0, 1, 0]]
    rrf = [0.03, 0.029, 0.02]
    assert F.mmr_select([1, 0, 0], v, rrf, 1.0, 2) == [0, 1]          # chỉ liên quan: giữ thứ tự
    assert F.mmr_select([1, 0, 0], v, rrf, 0.4, 2) == [0, 2]          # đa dạng: bỏ bản gần trùng
    assert F.mmr_select([1, 0, 0], v, rrf, 0.5, 5, "cosine")[0] == 0 and len(F.mmr_select([1, 0, 0], v, rrf, 0.5, 5)) == 3
    assert F.mmr_select([1, 0, 0], [], [], 0.5, 3) == []


def test_mmr_low_lambda_increases_diversity_metric(tmp_path):
    cs = [chunk(f"a::{i}", "học phí học lại tín chỉ", doc="same") for i in range(3)]
    for i, c in enumerate(cs):
        c["embed_text"] = f"[T] học phí học lại tín chỉ biến thể {i}"
    cs += [chunk("x::1", "học phí quy định khác", doc="other1"), chunk("y::1", "học lại phí", doc="other2")]
    rt = make_retriever(cs, tmp_path)
    r = rt.retrieve(Q, "c2", "hybrid_mmr", params={"mmr_lambda": 0.2})
    assert r.n_docs_top5 is not None and r.n_docs_top5 >= rt.retrieve(Q, "c2", "hybrid").n_docs_top5


def test_rerank_by_model_dispatch(tmp_path, monkeypatch):
    seen = []

    class Fake:
        def __init__(self, kind):
            self.kind = kind

        def score_logits(self, q, texts):
            return [float(len(t)) for t in texts]

    monkeypatch.setattr(RT, "get_reranker", lambda rcfg, kind=None, max_length=None: (seen.append((kind, max_length)), Fake(kind))[1])
    rt = make_retriever(CS, tmp_path)
    rt._reranker = None
    r = rt.retrieve(Q, "c2", "hybrid_rerank", params={"reranker": "ms_marco_minilm", "n_rerank": 4, "max_length": 256})
    assert seen[-1] == ("ms_marco_minilm", 256) and r.params == {"reranker": "ms_marco_minilm", "n_rerank": 4, "max_length": 256}
    assert len(r.candidates["rerank"]) == 4
    seen.clear()
    rt.retrieve(Q, "c2", "hybrid_rerank")   # không có params: reranker mặc định (get_reranker không nhận kind)
    assert seen[-1][0] is None


def test_kind_reranker_scores_and_unknown_kind(monkeypatch):
    with pytest.raises(ValueError):
        RR.make_kind_reranker({"hf_cache_dir": "x"}, "nope")
    assert set(RR.KINDS) == {"bge_onnx", "ms_marco_minilm", "minilm_biencoder"}

    class FakeST:
        def encode(self, texts, **kw):
            v = np.array([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
            return v[: len(texts)]

    be = RR.MiniLMBiEncoder.__new__(RR.MiniLMBiEncoder)
    be.m = FakeST()
    assert be.score_logits("q", ["same", "other"]) == pytest.approx([1.0, 0.0])
