"""rescore của đánh giá end-to-end: bỏ câu rời dev, tính lại citation khi span đổi, chấm lại judge khi đáp án vàng đổi. Không cần mạng."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.evaluation import retrieval_eval as RE  # noqa: E402
from rag.evaluation import testset as T  # noqa: E402
from rag.generation import e2e_eval as E  # noqa: E402


def ix():
    i = RE.ChunkIndex()
    i.chunks = {"c1": {"doc_id": "A", "cs": 0, "ce": 100, "elen": 100, "parent": None, "content": None},
                "c2": {"doc_id": "A", "cs": 500, "ce": 600, "elen": 100, "parent": None, "content": None}}
    i.parents = {}
    return i


def q(i, status="accepted", split="dev", gold="650.000 đồng", spans=((0, 100),), beh="answer"):
    return T.new_question(id=i, question=f"Câu {i}?", expected_behavior=beh, answer_ref=gold, split=split,
                          expected=[{"doc_id": "A", "char_start": s, "char_end": e, "quote": "x"} for s, e in spans],
                          review={"status": status, "reviewer": "a", "time": "", "note": ""})


def rec(i, mode="v4_text", **kw):
    r = {"id": i, "mode": mode, "question": f"Câu {i}?", "expected": "answer", "actual": "answer", "answer": "Học phí 650.000 đồng [1].", "number_recall": 1.0,
         "citation_hit": True, "judge": {"diem": 2}, "ctx": [{"id": "c1", "parent": False, "truncated": False, "text": "t"}]}
    r.update(kw)
    return r


def judge_stub(calls):
    def f(question, gold, answer):
        calls.append((question, gold))
        return {"diem": 1, "ly_do": "x"}
    return f


def test_drop_when_not_in_dev_and_unchanged_keeps_scores():
    cur = [q("q1"), q("q2", status="rejected"), q("q3", split="test")]
    base = [q("q1"), q("q2"), q("q3", split="dev")]
    calls = []
    out, N = E.rescore([rec("q1"), rec("q2"), rec("q3")], cur, base, lambda r: (r["ctx"], False), judge_stub(calls), ix())
    assert [r["id"] for r in out] == ["q1"] and set(N["dropped"]) == {"q2", "q3"}
    assert out[0]["judge"] == {"diem": 2} and out[0]["citation_hit"] is True and calls == [] and N["citation_recomputed"] == []


def test_span_change_recomputes_citation_only():
    cur = [q("q1", spans=((500, 600),))]            # span chuyển sang c2; câu trả lời chỉ trích [1] = c1
    base = [q("q1", spans=((0, 100),))]
    calls = []
    out, N = E.rescore([rec("q1")], cur, base, lambda r: (r["ctx"], False), judge_stub(calls), ix())
    assert out[0]["citation_hit"] is False and N["span_changed"] == ["q1"] and calls == [] and out[0]["judge"] == {"diem": 2}


def test_gold_change_recomputes_number_recall_and_rejudges():
    cur = [q("q1", gold="700.000 đồng")]
    base = [q("q1", gold="650.000 đồng")]
    calls = []
    out, N = E.rescore([rec("q1")], cur, base, lambda r: (r["ctx"], False), judge_stub(calls), ix())
    assert out[0]["number_recall"] == 0.0 and out[0]["judge"]["diem"] == 1 and len(calls) == 1 and calls[0][1] == "700.000 đồng" and N["gold_changed"] == ["q1"]
    out2, N2 = E.rescore([rec("q1")], cur, base, lambda r: (r["ctx"], False), judge_stub([]), ix(), use_judge=False)   # --no-judge giữ điểm cũ
    assert out2[0]["judge"] == {"diem": 2}


def test_run_records_with_gold_and_spans_need_no_baseline_and_unknown_baseline_is_reported():
    cur = [q("q1", gold="700.000 đồng", spans=((500, 600),)), q("q2")]
    r1 = rec("q1", gold="650.000 đồng", spans=[("A", 0, 100)])
    calls = []
    out, N = E.rescore([r1, rec("q2")], cur, None, lambda r: (r["ctx"], True), judge_stub(calls), ix())
    assert N["span_changed"] == ["q1"] and N["gold_changed"] == ["q1"] and N["khong_ro_ban_cu"] == ["q2"]
    assert len(calls) == 1 and N["judge_kept_unknown"] == [("q2", "v4_text")] and ("q2", "v4_text") in N["ctx_rebuilt"]


def test_behavior_change_updates_expected_and_clears_answer_metrics():
    cur = [q("q1", beh="ask_clarify_or_multi_version")]
    out, N = E.rescore([rec("q1")], cur, [q("q1")], lambda r: (r["ctx"], False), judge_stub([]), ix())
    assert out[0]["expected"] == "ask_clarify" and out[0]["judge"] is None and out[0]["number_recall"] is None and N["behavior_changed"] == ["q1"]


def test_find_baseline_matches_sha(tmp_path):
    p = tmp_path / "questions.jsonl"
    T.save_questions([q("q1")], p)
    sha = RE.sha256_file(p)
    T.save_questions([q("q1"), q("q2")], p)          # tạo .bak của bản cũ
    got = E.find_baseline(tmp_path, sha)
    assert got is not None and [r["id"] for r in got] == ["q1"]
    assert E.find_baseline(tmp_path, "0" * 64) is None
