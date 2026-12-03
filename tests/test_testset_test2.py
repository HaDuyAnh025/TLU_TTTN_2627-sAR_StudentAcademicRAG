"""Bộ riêng test2: quy tắc chia, đóng băng, bộ chấm (history, log truy hồi, báo theo nhom). Dùng đồ giả, không Qdrant/mạng."""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.evaluation import retrieval_eval as RE  # noqa: E402
from rag.evaluation import test2_eval as V  # noqa: E402
from rag.evaluation import test2_set as S  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402

CFG = {"seed": 42, "dev_n": 15, "min_dev_per_nhom": 1}
# đúng phân bố của bộ test2 thật: (nhom, behavior) -> số câu
CELLS = {("khong_dau", "answer"): 6, ("khong_dau", "refuse"): 4, ("viet_tat", "answer"): 5, ("viet_tat", "ask_clarify_or_multi_version"): 3,
         ("viet_tat", "refuse"): 2, ("ngan", "answer"): 3, ("ngan", "ask_clarify_or_multi_version"): 3, ("tiep_noi", "answer"): 4,
         ("tiep_noi", "ask_clarify_or_multi_version"): 1, ("tiep_noi", "refuse"): 1, ("ngoai_pham_vi", "refuse"): 8}


def make_rows() -> list[dict]:
    rows = []
    for (nhom, beh), n in CELLS.items():
        for _ in range(n):
            i = len(rows) + 1
            hist = [{"role": "user", "content": f"lượt trước {i}"}] if nhom == "tiep_noi" else []
            rows.append(T.new_question(id=f"t2_{i:03d}", question=f"câu {i}", expected_behavior=beh, nhom=nhom, history=hist, split="test2",
                                       ghi_chu="[Người viết] x" if nhom == "khong_dau" else "[AI viết]", doc_type="quy_che",
                                       review={"status": "accepted", "reviewer": "a", "time": "", "note": ""}))
    return rows


def test_split_respects_strata_rules_and_is_deterministic():
    rows = make_rows()
    assert T.assign_test2_split(rows, CFG) == {"dev2": 15, "test2": 25}
    for g in S.NHOM:
        grp = [r for r in rows if r["nhom"] == g]
        dev = sum(r["split"] == "dev2" for r in grp)
        assert 1 <= dev < len(grp) - dev, g
    cell = Counter((r["nhom"], r["expected_behavior"]) for r in rows if r["split"] == "dev2")
    assert all(abs(cell[k] - n * 15 / 40) < 1 for k, n in CELLS.items())   # lệch tỉ lệ dưới 1 câu mỗi ô
    again = list(reversed(make_rows()))                                    # thứ tự dòng không đổi kết quả
    T.assign_test2_split(again, CFG)
    assert {r["id"]: r["split"] for r in again} == {r["id"]: r["split"] for r in rows}
    assert {r["source_tag"] for r in rows if r["nhom"] == "khong_dau"} == {"Người viết"}
    with pytest.raises(ValueError):
        T.assign_test2_split(rows, CFG)                                    # không chia lại


def test_rejected_not_counted():
    rows = make_rows()
    rows[0]["review"]["status"] = "rejected"
    n = T.assign_test2_split(rows, CFG)
    assert n == {"dev2": 15, "test2": 24} and rows[0]["split"] == ""


def test_freeze_blocks_pending_and_detects_changes(tmp_path):
    rows = make_rows()
    cfg = {"paths": {"test2": tmp_path / "test2.jsonl", "test2_log": tmp_path / "log.jsonl"}, "test2_split": CFG}
    rows[0]["suggestion"] = {"action": "edit"}
    T.save_questions(rows, cfg["paths"]["test2"])
    with pytest.raises(SystemExit, match="t2_001"):
        S.split(cfg, doc_meta={})
    rows[0].pop("suggestion")
    T.assign_test2_split(rows, CFG)
    T.save_questions(rows, cfg["paths"]["test2"])
    S.freeze(cfg, tmp_path / "frozen")
    fz = S.parse_frozen(S.frozen_path(cfg))
    assert fz["dev2"] == {"n": 15, "sha256": S.fingerprint(rows, "dev2")["sha256"]}
    assert list((tmp_path / "frozen").glob("TEST2_FROZEN_*.md"))
    next(r for r in rows if r["split"] == "test2" and r["history"])["history"][0]["content"] = "đổi lượt trước"
    T.save_questions(rows, cfg["paths"]["test2"])
    with pytest.raises(SystemExit, match="khác"):
        S.freeze(cfg, tmp_path / "frozen")


def test_fingerprint_extra_is_off_by_default():
    rows = make_rows()
    a = T.split_fingerprint(rows, "test2")["sha256"]
    rows[0]["nhom"] = "khac"
    assert T.split_fingerprint(rows, "test2")["sha256"] == a
    assert T.split_fingerprint(rows, "test2", T.TEST2_FP_EXTRA)["sha256"] != a


IX = RE.ChunkIndex()
IX.chunks = {"c_goc": {"doc_id": "A", "cs": 0, "ce": 50, "elen": 50, "parent": None, "content": None},
             "c_dung": {"doc_id": "A", "cs": 100, "ce": 200, "elen": 100, "parent": None, "content": None}}
Q = {"id": "x_001", "question": "thế còn buổi tối", "history": [{"role": "user", "content": "Thư viện mở cửa mấy giờ?"}], "user_ctx": {},   # câu bịa
     "expected_behavior": "answer", "expected": [{"doc_id": "A", "char_start": 100, "char_end": 200, "quote": "q"}], "answer_ref": "24",
     "nhom": "tiep_noi", "source_tag": "AI viết"}


class FakeRetriever:
    def retrieve(self, query, *a, **k):
        hit = "c_dung" if "thư viện" in query else "c_goc"
        return SimpleNamespace(candidates={"ranked": [{"chunk_id": hit}]}, context={"items": [{"id": hit, "text": "t"}]})


class RewritingPipe:
    """Giả pipeline có history: viết lại câu tiếp nối rồi mới truy hồi."""

    def __init__(self, retriever):
        self.retriever = retriever

    def answer(self, query, user_ctx=None, history=None):
        q = f"{query} (thư viện mở cửa)" if history else query
        self.retriever.retrieve(q, "c2", "hybrid", user_ctx)
        return SimpleNamespace(behavior="refuse", reason="low_score", answer="", timings={}, usage={"calls": 0, "input_tokens": 0, "output_tokens": 0}, checks={})


class PlainPipe(RewritingPipe):
    def answer(self, query, user_ctx=None):
        return RewritingPipe.answer(self, query, user_ctx)


@pytest.mark.parametrize("cls,passed,rewritten,recall", [(RewritingPipe, True, True, 1.0), (PlainPipe, False, False, 0.0)])
def test_retrieval_is_scored_on_the_query_actually_used(cls, passed, rewritten, recall):
    recorder = V.RecordingRetriever(FakeRetriever())
    rec, rr = V.evaluate_question(Q, "v5_fuzzy", cls(recorder), {}, recorder, IX)
    assert rr["history_passed"] is passed and rr["query_rewritten"] is rewritten and rr["metrics"]["recall@1"] == recall
    assert (rec["expected"], rec["actual"], rec["nhom"], rec["source_tag"]) == ("answer", "refuse", "tiep_noi", "AI viết")
    md = V.summary_md({"split": "dev2", "run": "r", "n": 1, "sha256": "0" * 64, "history_supported": passed}, {"v5_fuzzy": [rec]}, [rr])
    assert "nhom=tiep_noi" in md and "x_001" in md
    assert md.count(V.SOURCE_TAG_NOTE) == 1 and "source_tag" not in md


def test_report_groups_by_nhom_only():
    recs = [{"id": "a", "nhom": "khong_dau", "source_tag": "Người viết"}, {"id": "b", "nhom": "ngan", "source_tag": "AI viết"}]
    assert [name for name, _ in V.groups(recs)] == ["toàn bộ", "nhom=khong_dau", "nhom=ngan"]
    md = V.summary_md({"split": "dev2", "run": "r", "n": 2, "sha256": "0" * 64, "history_supported": True}, {},
                      [{**r, "metrics": None} for r in recs])   # báo cáo chỉ truy hồi cũng có dòng ghi chú
    assert md.count(V.SOURCE_TAG_NOTE) == 1 and "source_tag" not in md and "Người viết]" in V.SOURCE_TAG_NOTE


def test_no_retrieval_log_means_no_retrieval_score():
    rr = V.retrieval_record(Q, [], IX)
    assert rr["metrics"] is None and rr["query_used"] is None


def test_real_pipeline_goes_through_recording_retriever():
    """Pipeline thật (không giả): truy hồi phải đi qua lớp ghi log; không có kết quả thì từ chối mà không gọi LLM."""
    from rag.generation.llm import llm_config

    class Empty:
        def retrieve(self, query, config, mode, user_ctx):
            pq = SimpleNamespace(khoa=None, bac_dao_tao=None, hoc_ky=None, nam_hoc=None, ma_hoc_phan=None, flags=[])
            return SimpleNamespace(config=config, mode=mode, parsed_query=pq, filters={}, bac_source="default", max_dense_cosine=None,
                                   max_bm25=None, max_rerank_logit=None, max_rerank_score=None, final=[], context={"items": []},
                                   candidates={"ranked": []}, timings={})

    recorder = V.RecordingRetriever(Empty())
    cfg = {**llm_config(), "metrics_log": None, "v2": {}}   # v2 tắt = v1
    pipe, last = V.build_pipeline(cfg, {"version_decision": "v5_json_quote"}, recorder, llm=object())
    rec, rr = V.evaluate_question(Q, "v5_fuzzy", pipe, last, recorder, IX)
    assert rec["reason"] == "no_results" and rr["queries"] == [Q["question"]] and last["pl"] is not None
    assert rr["history_passed"] is V.accepts_history(pipe.answer) and rr["query_rewritten"] is False
    assert V.retrieve_only({**Q, "history": []}, pipe, recorder, IX)["query_used"] == Q["question"]


def test_history_is_passed_as_previous_questions():
    seen = {}

    def answer(query, user_ctx=None, history=None):
        seen["history"] = history

    assert V.call_with_history(answer, Q)[1] is True and seen["history"] == [Q["history"][0]["content"]]
