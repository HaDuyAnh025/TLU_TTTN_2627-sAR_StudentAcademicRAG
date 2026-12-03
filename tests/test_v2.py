"""v2 (docs/eval_plan_v2.md mục 1): viết lại câu hội thoại, chuẩn hóa viết tắt, multi-query, cổng g1/g2, cache. LLM/retriever giả."""
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from rag.config import load_config  # noqa: E402
from rag.generation import query_rewrite as QR  # noqa: E402
from rag.generation.answer_cache import AnswerCache, make_key  # noqa: E402
from rag.generation.llm import LLMResult, app_llm_config, llm_config  # noqa: E402
from rag.pipeline import Pipeline  # noqa: E402

ABBREV = load_config("abbrev")
OFF = {"rewrite": {"enabled": False}, "normalize": {"mode": "b0"}, "gate": {"mode": "g0"}, "answer_cache": {"enabled": False}}


class FakeLLM:
    def __init__(self, rewrite=None, normalize=None, answer="Điểm đạt là 4,0 [1].", finish="stop"):
        self.rewrite, self.normalize, self.answer, self.finish, self.calls = rewrite, normalize, answer, finish, []

    def chat(self, messages, prompt_version=None, response_format=None, max_tokens=None):
        self.calls.append((prompt_version, messages, max_tokens, response_format))
        if prompt_version == "v2_rewrite":
            text = self.rewrite or ""
        elif prompt_version == "v2_normalize":
            text = self.normalize if isinstance(self.normalize, str) else json.dumps({"cau_hoi_chuan": self.normalize(messages[-1]["content"]) if self.normalize else messages[-1]["content"]})
        else:
            text = self.answer if self.answer.startswith("HÀNH VI") else "HÀNH VI: TRẢ_LỜI\n" + self.answer
        return LLMResult(text, 10, 5, 0.01, self.finish)

    def kinds(self):
        return [c[0] for c in self.calls]


class FakeRetriever:
    def __init__(self, dense=0.7, bm25=30.0, terms=5, hit=True):
        self.calls, self.dense, self.bm25, self.terms, self.hit = [], dense, bm25, terms, hit

    def retrieve(self, query, config, mode, user_ctx, params=None):
        self.calls.append((query, user_ctx, params))
        pq = SimpleNamespace(khoa=(user_ctx or {}).get("khoa"), bac_dao_tao=None, hoc_ky=None, nam_hoc=None, ma_hoc_phan=[], flags={})
        item = {"id": "d::1", "children": ["d::1"], "text": "[Quy chế > Điều 9] Điểm đạt là 4,0.",
                "citation": {"doc_id": "d", "breadcrumb": "Quy chế > Điều 9", "page_start": 1, "page_end": 1, "source_url": None}}
        final = [{"chunk_id": "d::1", "final_score": 0.03, "payload": {"doc_id": "d", "title": "Quy chế", "khoa_tu": None, "khoa_den": None, "embed_text": item["text"]}}]
        return SimpleNamespace(config=config, mode=mode, parsed_query=pq, filters={}, bac_source="default", max_dense_cosine=self.dense, max_bm25=self.bm25,
                               n_query_terms=self.terms, max_rerank_logit=None, max_rerank_score=None, final=final if self.hit else [],
                               context={"items": [item] if self.hit else [], "tokens": 10}, candidates={"ranked": []}, timings={})


def mk(v2=None, llm=None, retriever=None, **kw) -> Pipeline:
    cfg = {**llm_config(), "metrics_log": None, "v2": {**OFF, **(v2 or {})}}
    return Pipeline(cfg, retriever=retriever or FakeRetriever(), llm=llm or FakeLLM(), groups={}, abbrev=ABBREV, **kw)


# ------------------------------------------------------------------ mặc định = v1
def test_evaluation_config_is_v1_and_app_config_is_the_chosen_v2(monkeypatch):
    assert "v2" not in llm_config()                                   # script/đánh giá = v1 đóng băng
    v2 = app_llm_config()["v2"]
    assert v2["rewrite"]["enabled"] is True and v2["normalize"]["mode"] == "b1" and v2["gate"]["mode"] == "g0" and v2["answer_cache"]["enabled"] is True
    assert Pipeline(app_llm_config()).gate_thresholds()["min_bm25"] == llm_config()["refusal"]["min_bm25"]
    from rag.generation import llm as L
    real = L.load_config
    monkeypatch.setattr(L, "load_config", lambda n: {**real(n), "app_enabled": False} if n == "v2" else real(n))
    assert app_llm_config()["v2"] == {}                               # cờ giữ lại v1


def test_flags_off_means_one_retrieval_one_answer_call_with_original_question():
    llm, ret = FakeLLM(), FakeRetriever()
    r = mk(llm=llm, retriever=ret).answer("hp k38 bn?", history=["Học phí khóa 38?"], use_cache=True)
    assert r.behavior == "answer" and ret.calls == [("hp k38 bn?", None, None)] and llm.kinds() == [llm_config()["prompt_version"]]
    assert "rewrite" not in r.retrieval and "mode" not in r.checks["relevance_gate"]


# ------------------------------------------------------------------ A. hội thoại
def test_rewrite_uses_history_and_logs_standalone_question():
    llm, ret = FakeLLM(rewrite="Khóa 39 bị cảnh báo học tập khi nào?"), FakeRetriever()
    r = mk({"rewrite": {"enabled": True, "max_history": 3, "max_tokens": 120}}, llm, ret).answer(
        "thế khóa 39?", history=["a", "b", {"role": "assistant", "content": "KHÔNG GỬI"}, {"role": "user", "content": "c"}, "Khóa 38 bị cảnh báo khi nào?"])
    assert ret.calls[0][0] == "Khóa 39 bị cảnh báo học tập khi nào?" and r.question == "thế khóa 39?" and r.retrieval["rewrite"] == ret.calls[0][0]
    prompt = llm.calls[0][1][1]["content"]
    assert llm.calls[0][0] == "v2_rewrite" and llm.calls[0][2] == 120 and "KHÔNG GỬI" not in prompt and "1. b" in prompt and "1. a" not in prompt   # tối đa 3 lượt
    assert llm.calls[1][1][-1]["content"].count("Khóa 39 bị cảnh báo") >= 1 and r.usage["calls"] == 2


def test_no_history_skips_rewrite():
    llm = FakeLLM(rewrite="x")
    mk({"rewrite": {"enabled": True}}, llm).answer("Điểm đạt?", history=[])
    assert "v2_rewrite" not in llm.kinds()


@pytest.mark.parametrize("out,finish", [("", "stop"), ("dòng 1\ndòng 2", "stop"), ("bị cắt", "length"), ("x" * 1001, "stop")])
def test_bad_rewrite_falls_back_to_current_question(out, finish):
    q, _, note = QR.rewrite(FakeLLM(rewrite=out, finish=finish), "còn lại?", ["Học phí?"])
    assert q == "còn lại?" and note.startswith("dung_cau_goc")


@pytest.mark.parametrize("rewritten,current,ctx,expected", [
    ("Học bổng khóa 38 xét thế nào?", "còn học bổng?", {"khoa": 39}, "Học bổng khóa 39 xét thế nào?"),   # khóa lấy từ lượt trước, khác khóa đã khai
    ("Học bổng K38 xét thế nào?", "còn học bổng?", {"khoa": 39}, "Học bổng K39 xét thế nào?"),
    ("Học bổng khóa 37 xét thế nào?", "còn khóa 37?", {"khoa": 39}, "Học bổng khóa 37 xét thế nào?"),     # câu hiện tại nêu khóa: thắng
    ("Học bổng khóa 38 xét thế nào?", "còn học bổng?", None, "Học bổng khóa 38 xét thế nào?"),
])
def test_declared_khoa_is_kept(rewritten, current, ctx, expected):
    assert QR.keep_declared_khoa(rewritten, current, ctx) == expected


def test_unfixable_khoa_conflict_falls_back():
    assert QR.keep_declared_khoa("So sánh khóa 37, 38", "so sánh giúp", {"khoa": 39}) is None


def test_personal_history_is_never_sent_to_llm_and_rewritten_personal_is_blocked():
    llm = FakeLLM(rewrite="Điểm của Nguyễn Văn An là bao nhiêu?")
    r = mk({"rewrite": {"enabled": True}}, llm).answer("thế bạn ấy?", history=["Điểm của Trần Thị Bình?", "Quy định thi lại?"])
    assert "Trần Thị Bình" not in llm.calls[0][1][1]["content"]
    assert r.behavior == "refuse" and r.reason == "personal_info" and llm.kinds() == ["v2_rewrite"] and r.usage["calls"] == 1


# ------------------------------------------------------------------ B. chuẩn hóa
@pytest.mark.parametrize("raw,out", [
    ("hp k38 là bn", "học phí khóa 38 là bao nhiêu"), ("đkhp hk1 đc ko", "đăng ký học phần học kỳ 1 được không"), ("ctđt và kltn của sv", "chương trình đào tạo và khóa luận tốt nghiệp của sinh viên"),
    ("gv xét tn, hv, tb, kq", "giảng viên xét tốt nghiệp, học vụ, trung bình, kết quả"), ("HP K 38 bao nhiêu TC k", "học phí khóa 38 bao nhiêu tín chỉ không"),
    ("shp, thk, mã AB123, kỳ", "shp, thk, mã AB123, kỳ"),   # chỉ khớp token trọn vẹn
])
def test_expand_abbrev(raw, out):
    assert QR.expand_abbrev(raw, ABBREV) == out


def test_normalize_sends_expanded_text_with_json_schema():
    llm = FakeLLM(normalize=lambda s: "Học phí khóa 38 là bao nhiêu?")
    q, _, note = QR.normalize(llm, "hoc phi k38 la bn", ABBREV)
    assert q == "Học phí khóa 38 là bao nhiêu?" and note == "ok"
    kind, msgs, max_tokens, fmt = llm.calls[0]
    assert msgs[-1]["content"] == "hoc phi khóa 38 la bao nhiêu" and max_tokens == 120 and fmt["json_schema"]["strict"] is True


@pytest.mark.parametrize("llm_out", ["không phải json", '{"khac": 1}', '{"cau_hoi_chuan": ""}', '{"cau_hoi_chuan": "Học phí khóa 39?"}',
                                     '{"cau_hoi_chuan": "Học phí?"}', '{"cau_hoi_chuan": "Học phí khóa 38 năm 2025?"}'])
def test_normalize_falls_back_when_check_fails(llm_out):
    q, _, note = QR.normalize(FakeLLM(normalize=llm_out), "hp k38?", ABBREV)
    assert q == "hp k38?" and note.startswith("dung_cau_goc")


def test_b1_uses_canonical_for_retrieval_gate_and_answer():
    llm, ret = FakeLLM(normalize=lambda s: "Điểm đạt của khóa 38?"), FakeRetriever()
    r = mk({"normalize": {"mode": "b1"}}, llm, ret).answer("diem dat k38?")
    assert ret.calls == [("Điểm đạt của khóa 38?", None, None)] and r.retrieval["normalize"] == "Điểm đạt của khóa 38?" and r.question == "diem dat k38?"
    assert "Điểm đạt của khóa 38?" in llm.calls[-1][1][-1]["content"] and r.usage["calls"] == 2


def test_b2_passes_input_question_as_extra_query_only_when_different():
    llm, ret = FakeLLM(normalize=lambda s: "Điểm đạt?"), FakeRetriever()
    mk({"normalize": {"mode": "b2"}}, llm, ret).answer("diem dat?")
    assert ret.calls[0][0] == "Điểm đạt?" and ret.calls[0][2] == {"extra_queries": ["diem dat?"]}
    ret2 = FakeRetriever()
    mk({"normalize": {"mode": "b2"}}, FakeLLM(), ret2).answer("Điểm đạt?")
    assert ret2.calls[0][2] is None


def test_diacritics_revealing_personal_question_is_blocked():
    llm = FakeLLM(normalize=lambda s: "Điểm của tôi là bao nhiêu?")
    r = mk({"normalize": {"mode": "b1"}}, llm).answer("diem cua toi la bn")
    assert r.reason == "personal_info" and llm.kinds() == ["v2_normalize"]


def test_retriever_multi_query_merges_with_rrf(monkeypatch):
    from rag.retrieval import retriever as R

    def point(pid, text):
        return SimpleNamespace(id=pid, score=1.0, payload={"chunk_id": pid, "doc_id": pid, "embed_text": text})

    monkeypatch.setattr(R, "search_dense", lambda cl, n, vec, flt, k, *a: [point("a", "A")] if vec == [1] else [point("b", "B")])
    monkeypatch.setattr(R, "search_sparse", lambda cl, n, q, flt, k: [point("c", "C")] if q == "câu chuẩn" else [point("b", "B")])
    emb = SimpleNamespace(embed=lambda q: [1] if q == "câu chuẩn" else [2])
    ret = R.Retriever(cfg={"qdrant": {"collections": {"c2": "x"}}}, client=object(), embedder=emb)
    res, ranked, key, _ = ret.first_stage("câu chuẩn", "c2", "hybrid", None, {"extra_queries": ["cau goc"]})
    assert [c["chunk_id"] for c in ranked][0] == "b" and {c["chunk_id"] for c in ranked} == {"a", "b", "c"}   # b có ở 2 danh sách của câu phụ
    assert key == "rrf" and {"dense_2", "bm25_2"} <= set(res.candidates) and res.n_query_terms >= 1 and res.max_dense_cosine == 1.0
    base, ranked1, _, _ = ret.first_stage("câu chuẩn", "c2", "hybrid", None)
    assert {c["chunk_id"] for c in ranked1} == {"a", "c"} and "dense_2" not in base.candidates


# ------------------------------------------------------------------ C. cổng
@pytest.mark.parametrize("gate,dense,bm25,terms,blocked", [
    ({"mode": "g0"}, 0.46, 30.0, 5, True), ({"mode": "g0"}, 0.7, 18.0, 5, True), ({"mode": "g0"}, 0.7, 18.1, 5, False),
    ({"mode": "g1", "g1": {"min_dense_cosine": 0.5}}, 0.49, 99.0, 5, True), ({"mode": "g1", "g1": {"min_dense_cosine": 0.5}}, 0.51, 1.0, 5, False),
    ({"mode": "g2", "g2": {"min_dense_cosine": 0.4, "min_bm25_per_term": 3.0}}, 0.6, 14.9, 5, True),
    ({"mode": "g2", "g2": {"min_dense_cosine": 0.4, "min_bm25_per_term": 3.0}}, 0.6, 15.0, 5, False),
    ({"mode": "g2", "g2": {"min_dense_cosine": 0.4, "min_bm25_per_term": 3.0}}, 0.39, 99.0, 5, True),
    ({"mode": "g2", "g2": {"min_dense_cosine": 0.4, "min_bm25_per_term": 3.0}}, 0.6, None, 0, False),
])
def test_gates(gate, dense, bm25, terms, blocked):
    p = mk({"gate": gate}, retriever=FakeRetriever(dense, bm25, terms))
    r = p.answer("Điểm đạt?")
    assert (r.reason == "low_score") is blocked
    if gate["mode"] == "g2":
        assert r.checks["relevance_gate"]["n_query_terms"] == terms and r.checks["relevance_gate"]["min_bm25_per_term"] == 3.0


@pytest.mark.parametrize("gate", [{"mode": "g1"}, {"mode": "g2", "g2": {"min_dense_cosine": 0.4}}, {"mode": "g9"}])
def test_gate_without_threshold_fails_loudly(gate):
    with pytest.raises(ValueError):
        mk({"gate": gate})


def test_bad_normalize_mode_is_rejected():
    with pytest.raises(ValueError):
        mk({"normalize": {"mode": "off"}})


# ------------------------------------------------------------------ D. cache
CACHE_ON = {"answer_cache": {"enabled": True, "ttl_days": 7}}


def test_cache_hit_skips_llm_and_retrieval(tmp_path):
    llm, ret = FakeLLM(), FakeRetriever()
    p = mk(CACHE_ON, llm, ret, cache=AnswerCache(tmp_path / "c.sqlite"))
    a = p.answer("Điểm đạt?", use_cache=True)
    b = p.answer("  điểm   ĐẠT?", use_cache=True)
    assert len(ret.calls) == 1 and len(llm.calls) == 1 and b.answer == a.answer and b.question == "  điểm   ĐẠT?"
    assert b.checks["cache_hit"] is True and b.usage["calls"] == 0 and b.usage["cost_usd"] == 0 and list(b.citations) == [1]
    p.answer("Điểm đạt?", {"khoa": 38}, use_cache=True)   # khác user_ctx
    assert len(ret.calls) == 2


def test_cache_not_used_for_eval_regenerate_or_when_disabled(tmp_path):
    ret = FakeRetriever()
    p = mk(CACHE_ON, retriever=ret, cache=AnswerCache(tmp_path / "c.sqlite"))
    p.answer("Điểm đạt?")                 # đánh giá, /api/ask, tạo lại: use_cache mặc định False
    p.answer("Điểm đạt?")
    assert len(ret.calls) == 2 and p.cache.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 0
    off = mk(retriever=ret)
    off.answer("Điểm đạt?", use_cache=True)
    assert off.cache is None


@pytest.mark.parametrize("question,retriever,llm,cached", [
    ("Điểm đạt?", FakeRetriever(dense=0.1), FakeLLM(), 1),                                       # từ chối (no_source): cache
    ("Điểm của tôi là bao nhiêu?", FakeRetriever(), FakeLLM(), 0),                                # cá nhân
    ("Em A12345 hỏi điểm đạt?", FakeRetriever(), FakeLLM(), 0),                                   # có mã sinh viên
    ("Điểm đạt?", FakeRetriever(), FakeLLM(answer="HÀNH VI: KHÁC_THEO_KHÓA\n-"), None),
])
def test_what_gets_cached(tmp_path, question, retriever, llm, cached):
    p = mk(CACHE_ON, llm, retriever, cache=AnswerCache(tmp_path / "c.sqlite"))
    r = p.answer(question, use_cache=True)
    n = p.cache.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
    assert n == 2 * (cached if cached is not None else int(r.behavior != "ask_clarify"))   # khóa gốc + khóa chuẩn
    assert question not in "".join(row[0] for row in p.cache.db.execute("SELECT result_json FROM answers"))


def test_cache_key_changes_with_config_and_frozen():
    k = make_key("Học phí?", {"khoa": 38}, "cfg1", "fz1")
    assert k == make_key("  học   phí? ", {"khoa": 38, "bac_dao_tao": None}, "cfg1", "fz1")
    assert len({k, make_key("Học phí?", {"khoa": 39}, "cfg1", "fz1"), make_key("Học phí?", {"khoa": 38}, "cfg2", "fz1"), make_key("Học phí?", {"khoa": 38}, "cfg1", "fz2")}) == 4
    assert mk().config_sha() == mk().config_sha() != mk({"normalize": {"mode": "b1"}}).config_sha()


def test_cache_ttl_and_threads(tmp_path):
    now = [1000.0]
    c = AnswerCache(tmp_path / "c.sqlite", ttl_days=7, clock=lambda: now[0])
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: (c.put(f"k{i}", {"a": i}), c.get(f"k{i}")), range(64)))
    assert c.get("k5") == {"a": 5} and c.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    now[0] += 7 * 86400 + 1
    assert c.get("k5") is None
    c.put("moi", {})
    assert c.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 1


# ------------------------------------------------------------------ chọn v2 (mục 2)
def _m(correct, rc, cost=0.01, lat=1.0):
    return {"n": 63, "n_correct": correct, "refuse_correct_n": rc, "cost_usd": cost, "latency_p50": lat}


def test_selection_rule_constraints_then_accuracy_then_cost():
    from rag.generation import v2_eval as V2
    base = _m(50, 16)
    cells = {"b0_g0": _m(50, 16), "b1_g0": _m(53, 15), "b1_g1": _m(56, 14), "b2_g0": _m(55, 16), "b2_g2": _m(53, 16, cost=0.005)}
    recall = {"b0_g0": 0.76, "b1_g0": 0.745, "b1_g1": 0.76, "b2_g0": 0.73, "b2_g2": 0.76}
    s = V2.select(cells, base, recall, 0.76)
    assert set(s["rejected"]) == {"b1_g1", "b2_g0"}                      # refuse_correct giảm 2 câu; recall giảm > 0,02
    assert s["winner"] == "b2_g2" and "chi phí" in s["reason"]           # hòa 53 câu với b1_g0: chi phí thấp hơn
    none = V2.select({"b1_g1": _m(60, 10)}, base, {"b1_g1": 0.76}, 0.76)
    assert none["winner"] == "b0_g0" and not none["eligible"]


def test_pick_thresholds_keeps_95_percent_of_answers():
    from rag.generation import v2_eval as V2
    sig = [{"expected": "answer", "dense": 0.5 + i / 100, "bm25": 30.0 + i, "n_terms": 10} for i in range(20)]
    sig += [{"expected": "refuse", "dense": d, "bm25": b, "n_terms": 10} for d, b in ((0.2, 5.0), (0.3, 10.0), (0.49, 40.0), (0.65, 20.0))]
    t = V2.pick_thresholds(sig)
    th, tb = t["g1"]["min_dense_cosine"], t["g2"]["min_bm25_per_term"]
    assert sum(s["dense"] < th for s in sig[:20]) <= 1 and sum(s["dense"] < th for s in sig[20:]) == 3
    assert sum(s["bm25"] / 10 < tb for s in sig[:20]) <= 1 and sum(s["bm25"] / 10 < tb for s in sig[20:]) == 3
    p = mk({**V2.v2_config("b1", "g2", {"b1": t}, rewrite=False)})
    assert p.gate_thresholds()["min_bm25_per_term"] == tb


def test_memo_reuses_identical_calls_and_keeps_timing():
    from rag.generation import v2_eval as V2
    llm, clock = FakeLLM(), V2.Clock()
    memo = V2.MemoLLM(llm, clock)
    a = memo.chat([{"role": "user", "content": "x"}], "p")
    b = memo.chat([{"role": "user", "content": "x"}], "p")
    memo.chat([{"role": "user", "content": "y"}], "p")
    assert a is b and len(llm.calls) == 2 and len(memo.spent) == 2 and clock.saved == pytest.approx(a.seconds)
    emb = V2.MemoEmbedder(SimpleNamespace(embed=lambda t: [len(t)]), clock)
    assert emb.embed("ab") == emb.embed("ab") == [2]


def test_paired_diff():
    from rag.generation import v2_eval as V2
    a = [{"id": str(i), "expected": "answer", "actual": "answer" if i < 5 else "refuse"} for i in range(10)]
    b = [{"id": str(i), "expected": "answer", "actual": "answer"} for i in range(10)]
    mean, lo, hi = V2.paired_diff(a, b)
    assert mean == 0.5 and 0 < lo <= mean <= hi <= 1


# ------------------------------------------------------------------ cache theo câu gốc (trước mọi lần gọi LLM)
ALL_ON = {"rewrite": {"enabled": True, "max_history": 3}, "normalize": {"mode": "b1"}, **CACHE_ON}


class SlowLLM(FakeLLM):
    def chat(self, *a, **k):
        time.sleep(0.3)   # mỗi lần gọi LLM chậm hơn ngưỡng 200 ms
        return super().chat(*a, **k)


@pytest.mark.parametrize("history", [None, ["Quy chế quy định điểm đạt thế nào?"]])
def test_repeated_question_hits_without_llm_under_200ms(tmp_path, history):
    llm, ret = SlowLLM(rewrite="Điểm đạt của học phần là bao nhiêu?", normalize=lambda s: "Điểm đạt là bao nhiêu?"), FakeRetriever()
    p = mk(ALL_ON, llm, ret, cache=AnswerCache(tmp_path / "c.sqlite"))
    p.config_sha()   # app làm bước này lúc warm-up
    a = p.answer("Diem dat?", {"khoa": 38}, history=history, use_cache=True)
    n_llm, n_ret = len(llm.calls), len(ret.calls)
    t = time.perf_counter()
    b = p.answer("  DIEM   dat? ", {"khoa": 38}, history=history, use_cache=True)
    assert time.perf_counter() - t < 0.2
    assert len(llm.calls) == n_llm and len(ret.calls) == n_ret and b.usage["calls"] == 0 and b.checks["cache_hit"] is True
    assert (b.answer, b.behavior, b.citations) == (a.answer, a.behavior, a.citations)


def test_raw_key_depends_on_history_and_ctx_and_falls_back_to_canonical(tmp_path):
    now = [time.time()]
    llm, ret = FakeLLM(rewrite="Điểm đạt là bao nhiêu?", normalize=lambda s: "Điểm đạt là bao nhiêu?"), FakeRetriever()
    cache = AnswerCache(tmp_path / "c.sqlite", clock=lambda: now[0])
    p = mk(ALL_ON, llm, ret, cache=cache)
    p.answer("diem dat?", use_cache=True)
    first_written = now[0]
    now[0] += 1000
    r = p.answer("diem dat?", history=["Câu trước?"], use_cache=True)      # history khác: trượt khóa gốc, vẫn gọi LLM, trúng khóa chuẩn
    assert r.checks["cache_hit"] is True and r.usage["calls"] == 2 and len(ret.calls) == 1
    n_llm = len(llm.calls)
    again = p.answer("diem dat?", history=["Câu trước?"], use_cache=True)   # đã chép sang khóa gốc: không gọi LLM nữa
    assert again.usage["calls"] == 0 and len(llm.calls) == n_llm and len(ret.calls) == 1
    assert [row[0] for row in cache.db.execute("SELECT DISTINCT created FROM answers")] == [first_written]   # chép khóa giữ tuổi cũ (không kéo dài TTL)
    p.answer("diem dat?", {"khoa": 39}, use_cache=True)                      # user_ctx khác: truy hồi lại
    assert len(ret.calls) == 2


def test_raw_hit_keeps_refusal_classification_without_storing_question(tmp_path):
    from rag.app_store import mapping as MP

    llm = FakeLLM(normalize=lambda s: "Học phí Đại học Ngoại thương?")
    p = mk({"normalize": {"mode": "b1"}, **CACHE_ON}, llm, FakeRetriever(dense=0.6, bm25=1.0), cache=AnswerCache(tmp_path / "c.sqlite"))
    first, second = (p.answer("hp dh ngoai thuong?", use_cache=True).to_dict() for _ in range(2))
    assert second["checks"]["cache_hit"] is True and "normalize" not in second["retrieval"]
    kinds = [MP.message_fields(x, None, {})["refusal_kind"] for x in (first, second)]
    assert kinds == ["out_of_scope", "out_of_scope"]
    dump = "".join(row[0] for row in p.cache.db.execute("SELECT result_json FROM answers"))
    assert "Ngoại thương" not in dump and "ngoai thuong" not in dump
