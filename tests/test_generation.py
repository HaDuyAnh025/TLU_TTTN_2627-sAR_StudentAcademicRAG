"""Test tầng sinh câu trả lời: không gọi mạng (retriever giả, LLM giả)."""
from __future__ import annotations

import pytest

from rag.generation import guardrails as G
from rag.generation import prompts as P
from rag.generation.llm import LLMResult, cost_usd
from rag.pipeline import Pipeline
from rag.retrieval.query_parser import parse_query
from rag.retrieval.retriever import RetrievalResult


# ------------------------------------------------------------------------------------------------ dữ liệu giả
def chunk(cid, doc, title, text, khoa_tu=None, khoa_den=None, score=0.0328):
    return {"chunk_id": cid, "final_score": score, "payload": {
        "chunk_id": cid, "doc_id": doc, "title": title, "khoa_tu": khoa_tu, "khoa_den": khoa_den, "embed_text": f"[{title}] {text}", "content": text,
        "page_start": 1, "page_end": 2, "source_url": f"http://x/{doc}"}}


def make_result(query, chunks, ctx=None, rrf=0.0328, rerank_logit=None, mode="hybrid", dense=0.70, bm25=12.0):
    items = [{"id": c["chunk_id"], "parent": False, "children": [c["chunk_id"]], "text": c["payload"]["embed_text"], "tokens": 20,
              "truncated": False, "citation": {"breadcrumb": c["payload"]["title"], "doc_id": c["payload"]["doc_id"], "page_start": 1,
                                               "page_end": 2, "source_url": c["payload"]["source_url"]}} for c in chunks]
    return RetrievalResult(query=query, config="c2", mode=mode, parsed_query=parse_query(query, ctx), filters={}, candidates={"rrf": [{"score": rrf}]},
                           final=chunks, context={"items": items, "tokens": 20 * len(items), "budget": 1500, "sources": []},
                           max_rerank_logit=rerank_logit, max_rerank_score=None, max_dense_cosine=dense, max_bm25=bm25, timings={"dense": 0.01})


class FakeRetriever:
    def __init__(self, chunks, **kw):
        self.chunks, self.kw, self.calls = chunks, kw, []

    def retrieve(self, query, config, mode, user_ctx=None):
        self.calls.append((query, config, mode, user_ctx))
        return make_result(query, self.chunks, user_ctx, **self.kw)


class FakeLLM:
    def __init__(self, *texts):
        self.texts, self.calls, self.kwargs = list(texts), [], []

    def chat(self, messages, prompt_version=None, **kw):
        self.calls.append(messages)
        self.kwargs.append(kw)
        t = self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]
        return LLMResult(t, 100, 40, 0.5, "stop")


def cfg(**over):
    c = {"model": "m", "temperature": 0, "max_output_tokens": 600, "price_per_1m_tokens": {"input": None, "output": None},
         "prompt_version": "v1", "retrieval": {"config": "c2", "mode": "hybrid"}, "refusal": {"min_dense_cosine": None, "min_rerank_logit": None},
         "multi_version": "ask_clarify", "max_regenerations": 1,
         "personal_info": {"enabled": True, "message": "KHÔNG TRA CỨU CÁ NHÂN"},
         "contacts": [{"keywords": ["học phí"], "department": "Phòng Tài chính - Kế toán"}], "default_contact": "Phòng Đào tạo"}
    c.update(over)
    return c


ONE = [chunk("a::1", "d1", "QUY ĐỊNH Học phí học lại", "Học phí học lại là 650.000 đồng mỗi tín chỉ. Mức điểm cần đạt là 4,0.")]
GOOD = "- Học phí học lại là 650.000 đồng mỗi tín chỉ [1].\n- Điểm cần đạt là 4.0 [1].\n\nNguồn:\n[1] QUY ĐỊNH Học phí học lại, trang 1-2"


def pipe(chunks=ONE, llm=None, retr_kw=None, **over):
    return Pipeline(cfg(**over), FakeRetriever(chunks, **(retr_kw or {})), llm or FakeLLM(GOOD))


# ------------------------------------------------------------------------------------------------ chặn câu hỏi cá nhân
@pytest.mark.parametrize("q", [
    "Điểm tổng kết học kỳ I của sinh viên Nguyễn Văn An là bao nhiêu?",
    "Nguyễn Thị Hoa có bị cảnh báo học vụ không?",
    "Học phí của bạn Trần Minh Quân còn nợ bao nhiêu?",
    "Cho mình xem bảng điểm của mã sinh viên 2021603456",
    "Điểm của tôi học kỳ này là bao nhiêu?",
    "Kết quả học tập của em có bị thôi học không",
])
def test_personal_query_blocked(q):
    ok, why = G.is_personal_query(q)
    assert ok and why


@pytest.mark.parametrize("q", [
    "Điều kiện để bị buộc thôi học là gì?",
    "Học phí học lại khóa 38 là bao nhiêu?",
    "Học phần AE321 bao nhiêu tín chỉ?",
    "Lịch thi học kỳ I năm học 2025 - 2026",
    "Quy định của Trường Đại học Thăng Long về cảnh báo học vụ",
    "HỌC PHÍ KHÓA 38 LÀ BAO NHIÊU",
    "Sinh viên Khoa Công nghệ thông tin được miễn giảm học phí không?",
])
def test_normal_query_not_blocked(q):
    assert G.is_personal_query(q)[0] is False


def test_pipeline_blocks_personal_without_retrieval_or_llm():
    p = pipe()
    r = p.answer("Điểm tổng kết của sinh viên Nguyễn Văn An là bao nhiêu?")
    assert r.behavior == "refuse" and r.reason == "personal_info" and r.answer == "KHÔNG TRA CỨU CÁ NHÂN"
    assert p.retriever.calls == [] and p.llm.calls == [] and r.usage["calls"] == 0


# ------------------------------------------------------------------------------------------------ từ chối dưới ngưỡng
def test_refuse_below_dense_cosine_threshold_with_contact():
    p = pipe(refusal={"min_dense_cosine": 0.80, "min_rerank_logit": None}, retr_kw={"dense": 0.55})
    r = p.answer("Học phí học lại là bao nhiêu?")
    assert r.behavior == "refuse" and r.reason == "low_score" and "Phòng Tài chính - Kế toán" in r.answer
    assert p.llm.calls == [] and r.checks["relevance_gate"]["max_dense_cosine"] == 0.55
    ok = pipe(refusal={"min_dense_cosine": 0.50, "min_rerank_logit": None}, retr_kw={"dense": 0.55}).answer("Học phí học lại là bao nhiêu?")
    assert ok.behavior == "answer"  # đạt ngưỡng thì qua cổng
    # điểm RRF thấp KHÔNG làm từ chối (cổng không dùng RRF)
    assert pipe(refusal={"min_dense_cosine": 0.50, "min_rerank_logit": None}, retr_kw={"dense": 0.55, "rrf": 0.0001}).answer("Học phí?").behavior == "answer"


def test_refuse_below_rerank_logit_and_threshold_null_means_off():
    p = pipe(retr_kw={"rerank_logit": -3.0, "mode": "hybrid_rerank"}, refusal={"min_dense_cosine": None, "min_rerank_logit": 0.0})
    assert p.answer("Câu hỏi bất kỳ?").reason == "low_score"
    p2 = pipe(retr_kw={"rerank_logit": -3.0, "mode": "hybrid_rerank"})  # ngưỡng null: không từ chối theo điểm
    assert p2.answer("Học phí học lại là bao nhiêu?").behavior == "answer"


def test_refuse_when_no_results():
    p = pipe(chunks=[])
    r = p.answer("Học phí là bao nhiêu?")
    assert r.behavior == "refuse" and r.reason == "no_results" and p.llm.calls == []


# ------------------------------------------------------------------------------------------------ đa phiên bản theo khóa
VERS = [chunk("a::1", "d1", "QUYẾT ĐỊNH Ban hành Quy chế đào tạo", "Điều 10. Tối đa 25 tín chỉ.", None, 37),
        chunk("b::1", "d2", "QUYẾT ĐỊNH Ban hành Quy chế đào tạo", "Điều 9. Tối đa 24 tín chỉ.", 38, 38),
        chunk("c::1", "d3", "QUYẾT ĐỊNH Ban hành Quy chế đào tạo", "Điều 10. Tối đa 22 tín chỉ.", 39, 99)]


def test_detect_versions_same_document_topn():
    v = G.detect_versions([c["payload"] for c in VERS])
    assert [(x["khoa_tu"], x["khoa_den"]) for x in v] == [(None, 37), (38, 38), (39, 99)]
    assert G.detect_versions([c["payload"] for c in ONE]) == []
    same = [chunk("x::1", "d1", "T", "a", 38, 38), chunk("y::1", "d1", "T", "b", 38, 38)]  # cùng văn bản, cùng khóa
    assert G.detect_versions([c["payload"] for c in same]) == []
    # văn bản KHÁC NHAU chỉ khác khóa (tiêu đề khác ở số khóa): không phải phiên bản của một văn bản
    ver = [chunk("x::1", "d1", "Mức thu học phí Khoá 38", "a", 38, 38), chunk("y::1", "d2", "Mức thu học phí Khoá 39", "b", 39, 39)]
    assert G.detect_versions([c["payload"] for c in ver]) == []
    # mặc định xét top-5 (hạng 4 vẫn tính); top nhỏ hơn thì không
    far = [chunk("a::1", "d1", "QĐ A", "1", None, 37), chunk("b::1", "d9", "QĐ B", "2"), chunk("c::1", "d8", "QĐ C", "3"),
           chunk("d::1", "d2", "QĐ A", "4", 38, 38)]
    assert len(G.detect_versions([c["payload"] for c in far])) == 2 and G.detect_versions([c["payload"] for c in far], top=3) == []


def test_multi_version_without_khoa_asks_back_default():
    p = pipe(chunks=VERS)
    r = p.answer("Sinh viên được đăng ký tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "ask_clarify" and r.reason == "need_khoa" and "khóa nào" in r.answer
    assert r.followup["options"] == ["khóa 37 trở về trước", "khóa 38", "khóa 39 trở đi"] and p.llm.calls == []


def test_multi_version_not_triggered_when_khoa_known():
    for q, ctx in (("Tối đa bao nhiêu tín chỉ khóa 38?", None), ("Tối đa bao nhiêu tín chỉ?", {"khoa": 38})):
        p = pipe(chunks=VERS, llm=FakeLLM("Tối đa 24 tín chỉ [2].\nNguồn: [2] Quy chế"))
        r = p.answer(q, ctx)
        assert r.behavior == "answer" and len(p.llm.calls) == 1


def test_multi_version_config_answers_per_version():
    ans = "- Khóa 37 trở về trước: 25 tín chỉ [1].\n- Khóa 38: 24 tín chỉ [2].\n- Khóa 39 trở đi: 22 tín chỉ [3].\nNguồn:\n[1] a\n[2] b\n[3] c"
    p = pipe(chunks=VERS, llm=FakeLLM(ans), multi_version="multi_version")
    r = p.answer("Sinh viên được đăng ký tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "multi_version" and r.checks["citations"]["ok"]
    user = p.llm.calls[0][1]["content"]
    assert "NHIỀU PHIÊN BẢN" in user and "Phạm vi áp dụng: khóa 38" in user and "Phạm vi áp dụng: khóa 39 trở đi" in user


# ------------------------------------------------------------------------------------------------ trích dẫn
def test_check_citations():
    assert G.check_citations("Ý một [1]. Ý hai [2].", 2)["ok"]
    assert G.check_citations("Ý một [1, 2].", 2)["ok"]
    c = G.check_citations("Ý một [1]. Ý hai [5].", 2)
    assert not c["ok"] and c["invalid"] == [5]
    c = G.check_citations("Không có trích dẫn nào.", 2)
    assert not c["ok"] and c["missing"]
    assert not G.check_citations("Ý một.\nNguồn:\n[1] Văn bản", 2)["ok"]  # trích dẫn chỉ ở mục Nguồn: nội dung chưa dẫn nguồn


def test_regenerate_once_then_pass_on_bad_citation():
    llm = FakeLLM("Học phí là 650.000 đồng [9].", GOOD)
    p = pipe(llm=llm)
    r = p.answer("Học phí học lại?")
    assert r.behavior == "answer" and r.checks["regenerations"] == 1 and len(llm.calls) == 2
    assert "không hợp lệ" in llm.calls[1][-1]["content"] and llm.calls[1][-2]["role"] == "assistant"
    assert r.usage["calls"] == 2 and r.usage["input_tokens"] == 200


def test_citation_still_bad_after_one_regeneration_gives_uncertain_with_sources():
    llm = FakeLLM("Học phí là 650.000 đồng.", "Vẫn không trích dẫn 650.000 đồng.")
    p = pipe(llm=llm)
    r = p.answer("Học phí học lại?")
    assert r.behavior == "refuse" and r.reason == "citation_failed" and len(llm.calls) == 2  # tối đa 1 lần sinh lại
    assert "chưa chắc chắn" in r.answer and "[1]" in r.answer and r.citations[1]["doc_id"] == "d1"


def test_model_says_not_found_is_refusal_not_check_failure():
    llm = FakeLLM("Mình không tìm thấy thông tin này trong các văn bản được cung cấp.")
    r = pipe(llm=llm).answer("Học phí học lại?")
    assert r.behavior == "refuse" and r.reason == "not_in_context" and len(llm.calls) == 1


# ------------------------------------------------------------------------------------------------ số liệu
def test_number_normalization():
    assert G.norm_number("4,0") == G.norm_number("4.0") == "4"
    assert G.norm_number("650.000") == G.norm_number("650000") == "650000"
    assert G.norm_number("2,5") == "2.5"
    ctx = "Mức 650.000 đồng, điểm 4,0, AE321 có 3 tín chỉ, hạn 22/11/2024."
    assert G.unsupported_values("650000 đồng, điểm 4.0, AE321 3 tín chỉ, ngày 22/11/2024 [1]", ctx) == {"numbers": [], "codes": []}
    bad = G.unsupported_values("Học phí 700.000 đồng, mã AE999, điểm 4,5 [1]", ctx)
    assert bad["numbers"] == ["4.5", "700000"] and bad["codes"] == ["AE999"]
    assert G.unsupported_values("Khóa 38 có 3 tín chỉ [1]", ctx, question="Khóa 38?")["numbers"] == []  # số người dùng tự nêu
    assert G.unsupported_values("Có 3 tín chỉ [2].\nNguồn:\n[2] Văn bản, trang 17", ctx)["numbers"] == []  # trang trong mục Nguồn không tính


def test_unsupported_number_regenerates_once_then_ok():
    llm = FakeLLM("- Học phí học lại là 700.000 đồng [1].", GOOD)
    r = pipe(llm=llm).answer("Học phí học lại?")
    assert r.behavior == "answer" and r.checks["regenerations"] == 1 and r.checks["numbers"]["unsupported_numbers"] == []
    assert "700000" in llm.calls[1][-1]["content"]


def test_unsupported_number_still_present_drops_sentence_with_note():
    bad = "- Học phí học lại là 700.000 đồng [1].\n- Điểm cần đạt là 4,0 [1].\nNguồn:\n[1] QUY ĐỊNH Học phí học lại, trang 1-2"
    llm = FakeLLM(bad)
    r = pipe(llm=llm).answer("Học phí học lại?")
    assert len(llm.calls) == 2 and r.behavior == "answer"
    assert "700.000" not in r.answer and "4,0" in r.answer and P.NOTE_DROPPED in r.answer and "Nguồn:" in r.answer
    assert r.checks["numbers"]["dropped_sentences"] == 1 and r.checks["numbers"]["unsupported_numbers"] == ["700000"]


def test_drop_sentences_unit():
    text, n = G.drop_unsupported_sentences("Ý một có 99 [1].\nÝ hai có 4 [1].\nNguồn:\n[1] x, trang 99", {"numbers": ["99"], "codes": []})
    assert n == 1 and "99 [1]" not in text.split("Nguồn:")[0] and "Ý hai" in text and "trang 99" in text


# ------------------------------------------------------------------------------------------------ prompt, usage, dry-run
def test_prompt_version_and_sha_recorded():
    r = pipe().answer("Học phí học lại?")
    assert r.prompt_version == "v1" and r.prompt_sha256 == P.prompt_sha256("v1") and len(r.prompt_sha256) == 64
    assert P.prompt_sha256("v1") == P.prompt_sha256("v1")
    with pytest.raises(KeyError):
        P.get_prompt("v999")
    sys_msg = P.get_prompt("v1")["system"]
    for must in ("chỉ trả lời dựa trên", "[k]", "Nguồn", "không tìm thấy", "Giữ nguyên số liệu", "khóa / bậc / ngành"):
        assert must.lower() in sys_msg.lower()


def test_context_numbered_and_scope_in_prompt():
    llm = FakeLLM(GOOD)
    pipe(llm=llm).answer("Học phí học lại?", {"khoa": 38, "bac_dao_tao": "dai_hoc"})
    user = llm.calls[0][1]["content"]
    assert "[1] (Phạm vi áp dụng: mọi khóa)" in user and "khóa 38, bậc dai_hoc" in user


def test_cost_only_when_price_filled():
    assert cost_usd({"price_per_1m_tokens": {"input": None, "output": None}}, 1000, 500) is None
    assert cost_usd({"price_per_1m_tokens": {"input": 0.15, "output": 0.6}}, 1_000_000, 1_000_000) == pytest.approx(0.75)
    r = pipe(price_per_1m_tokens={"input": 0.15, "output": 0.6}).answer("Học phí học lại?")
    assert r.usage["cost_usd"] == pytest.approx(100 / 1e6 * 0.15 + 40 / 1e6 * 0.6)
    assert pipe().answer("Học phí học lại?").usage["cost_usd"] is None


def test_estimate_does_not_call_llm():
    p = pipe()
    rows = p.estimate(["Học phí học lại?", "Điểm của sinh viên Nguyễn Văn An là bao nhiêu?"])
    assert p.llm.calls == [] and rows[0]["calls"] == 1 and rows[0]["input_tokens"] > 50 and rows[1]["calls"] == 0
    p2 = pipe(chunks=VERS)
    assert p2.estimate(["Tối đa bao nhiêu tín chỉ?"])[0]["calls"] == 0  # sẽ hỏi lại khóa, không tốn LLM


def test_answer_result_to_dict_has_no_full_text():
    d = pipe().answer("Học phí học lại?").to_dict()
    assert set(d) >= {"answer", "behavior", "citations", "checks", "retrieval", "usage", "timings", "prompt_version", "prompt_sha256"}
    flat = str(d)
    assert "embed_text" not in flat and list(d["citations"]) == ["1"] and len(d["citations"]["1"]["excerpt"]) <= 401


# ------------------------------------------------------------------------------------------------ thứ tự xử lý (a) cá nhân -> (b) cổng -> (c) đa phiên bản -> (d) sinh
def test_gate_runs_before_version_detection():
    p = pipe(chunks=VERS, refusal={"min_dense_cosine": 0.8, "min_rerank_logit": None}, retr_kw={"dense": 0.4})
    r = p.answer("Câu hỏi không liên quan, không có khóa?")
    assert r.behavior == "refuse" and r.reason == "low_score" and r.followup is None and p.llm.calls == []  # KHÔNG hỏi lại khóa


def test_personal_runs_before_gate_and_retrieval():
    p = pipe(chunks=VERS, refusal={"min_dense_cosine": 0.99, "min_rerank_logit": None})
    r = p.answer("Học phí của sinh viên Nguyễn Văn An là bao nhiêu?")
    assert r.reason == "personal_info" and p.retriever.calls == []


HP = [chunk("a::1", "hp38", "QUYẾT ĐỊNH Mức thu học phí Khoá 38", "Học phí là 650.000 đồng mỗi tín chỉ.", 38, 38, score=0.033),
      chunk("b::1", "hp39", "QUYẾT ĐỊNH Mức thu học phí Khoá 39", "Học phí là 700.000 đồng mỗi tín chỉ.", 39, 39, score=0.032),
      chunk("c::1", "hp38", "QUYẾT ĐỊNH Mức thu học phí Khoá 38", "Học phí học lại tính theo tín chỉ.", 38, 38, score=0.031)]


def test_different_documents_differing_only_by_khoa_do_not_ask_back():
    ans = "Học phí là 650.000 đồng mỗi tín chỉ, áp dụng cho khóa 38 [1]." + chr(10) + "Nguồn:" + chr(10) + "[1] QUYẾT ĐỊNH Mức thu học phí Khoá 38"
    p = pipe(chunks=HP, llm=FakeLLM(ans))
    r = p.answer("Học phí là bao nhiêu?")  # không có khóa
    assert r.behavior == "answer" and r.followup is None and len(p.llm.calls) == 1
    user = p.llm.calls[0][1]["content"]
    assert "Phạm vi áp dụng: khóa 38" in user and "khóa 39" not in user.split("CÁC ĐOẠN VĂN BẢN:")[1].split("LƯU Ý")[0]  # chỉ giữ văn bản điểm cao nhất
    assert "văn bản có điểm liên quan cao nhất" in user and "nêu rõ văn bản đó áp dụng cho khóa nào" in user
    assert set(c["doc_id"] for c in r.citations.values()) == {"hp38"} and sorted(r.citations) == [1, 2]
    assert r.checks["versions"]["detected"] is False and r.checks["versions"]["restricted_to_top_doc"] == "hp38"


def test_known_khoa_does_not_restrict_documents():
    p = pipe(chunks=HP, llm=FakeLLM("Học phí là 650.000 đồng [1]." + chr(10) + "Nguồn: [1] x"))
    p.answer("Học phí khóa 38 là bao nhiêu?")
    user = p.llm.calls[0][1]["content"]
    assert "khóa 39" in user and "LƯU Ý" not in user


def test_ask_back_only_when_same_title_in_top3_different_khoa():
    p = pipe(chunks=VERS)
    r = p.answer("Điều kiện tốt nghiệp là gì?")
    assert r.behavior == "ask_clarify" and p.llm.calls == [] and r.checks["versions"]["detected"] is True


def test_estimate_follows_same_decisions():
    rows = pipe(chunks=HP).estimate(["Học phí là bao nhiêu?"])
    assert rows[0]["decision"] == "generate" and rows[0]["top_doc"] is True and rows[0]["calls"] == 1
    assert pipe(chunks=VERS).estimate(["x?"])[0]["decision"] == "ask_clarify"
    assert pipe(refusal={"min_dense_cosine": 0.9, "min_rerank_logit": None}, retr_kw={"dense": 0.3}).estimate(["x?"])[0]["decision"] == "refuse_low_score"


# ------------------------------------------------------------------------------------------------ RetrievalResult: max_dense_cosine / max_bm25 (Qdrant in-memory)
def test_retrieval_result_records_max_dense_cosine_and_bm25(tmp_path):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_retrieval import chunk as rchunk, make_retriever
    cs = [rchunk("a::1", "học phí học lại khóa 38 là 650.000 đồng", doc="hp38"), rchunk("b::1", "thông báo nghỉ học tạm thời", doc="nghi")]
    rt = make_retriever(cs, tmp_path)
    q = "học phí học lại khóa 38"
    h = rt.retrieve(q, "c2", "hybrid")
    assert h.max_dense_cosine is not None and -1.0 <= h.max_dense_cosine <= 1.0 and h.max_bm25 is not None and h.max_bm25 > 0
    d = rt.retrieve(q, "c2", "dense")
    assert d.max_dense_cosine is not None and d.max_bm25 is None
    b = rt.retrieve(q, "c2", "bm25")
    assert b.max_bm25 is not None and b.max_dense_cosine is None
    assert d.max_dense_cosine == pytest.approx(h.max_dense_cosine) and b.max_bm25 == pytest.approx(h.max_bm25)
    assert h.max_rerank_logit is None  # mode không rerank
    # cosine = 1.0 khi truy vấn trùng vector tài liệu (embedder giả one-hot theo văn bản)
    exact = rt.retrieve(cs[0]["embed_text"], "c2", "dense")
    assert exact.max_dense_cosine == pytest.approx(1.0, abs=1e-4)
    from rag.pipeline import summarize_retrieval
    s = summarize_retrieval(h)
    assert s["max_dense_cosine"] == h.max_dense_cosine and s["max_bm25"] == h.max_bm25 and "hybrid_score" not in s


def test_model_not_found_with_sources_section_is_refusal_not_citation_failure():
    raw = ("Mình không tìm thấy thông tin này trong các văn bản được cung cấp. Bạn có thể kiểm tra từ nguồn khác." + chr(10) + chr(10) +
           "Nguồn:" + chr(10) + "[1] THÔNG BÁO ... , trang.")
    llm = FakeLLM(raw)
    r = pipe(llm=llm).answer("Thời tiết Hà Nội ngày mai?")
    assert r.behavior == "refuse" and r.reason == "not_in_context" and len(llm.calls) == 1 and r.citations == {}


def test_prompt_v2_puts_pages_in_context_header_and_v1_unchanged():
    items = [{"text": "[T] a", "scope": "mọi khóa", "page_start": 3, "page_end": 4}, {"text": "[T] b", "scope": "khóa 38", "page_start": 7, "page_end": 7}]
    v2 = P.build_messages("v2", "q", items)[1]["content"]
    assert "[1] (Phạm vi áp dụng: mọi khóa; Trang: 3–4)" in v2 and "[2] (Phạm vi áp dụng: khóa 38; Trang: 7)" in v2
    v1 = P.build_messages("v1", "q", items)[1]["content"]
    assert "Trang:" not in v1 and "[1] (Phạm vi áp dụng: mọi khóa)" in v1
    assert P.prompt_sha256("v1") != P.prompt_sha256("v2")
    assert "đúng số trang ghi ở đầu mỗi đoạn" in P.get_prompt("v2")["system"] and "đúng số trang" not in P.get_prompt("v1")["system"]


# ------------------------------------------------------------------------------------------------ v3: top-5, LLM quyết định khi nhiều phiên bản, header mới
def test_real_config_threshold_and_defaults():
    from rag.generation.llm import llm_config
    c = llm_config()
    assert c["refusal"]["min_dense_cosine"] == 0.4640 and c["refusal"]["min_bm25"] == 18.04 and c["refusal"]["min_rerank_logit"] is None
    assert c["prompt_version"] == "v4" and c["multi_version"] == "llm_decide" and c["version_top_n"] == 5
    assert c["retrieval"]["mode"] == "hybrid" and c["price_per_1m_tokens"] == {"input": 0.15, "output": 0.6}


def pipe3(chunks=VERS, llm=None, **over):
    base = {"prompt_version": "v3", "multi_version": "llm_decide", "version_top_n": 5}
    base.update(over)
    return Pipeline(cfg(**base), FakeRetriever(chunks), llm)


def test_label_parsing():
    assert G.parse_behavior_label("HÀNH VI: KHÔNG_TÌM_THẤY") == ("not_found", "")
    assert G.parse_behavior_label("hành vi: khác theo khóa\nghi chú") == ("different", "ghi chú")
    assert G.parse_behavior_label("\n  HÀNH VI: GIỐNG_NHAU\nTối đa 25 tín chỉ [1].") == ("same", "Tối đa 25 tín chỉ [1].")
    assert G.parse_behavior_label("Tối đa 25 tín chỉ [1].")[0] is None and G.parse_behavior_label("HÀNH VI: LINH_TINH")[0] is None


def test_versions_detected_do_not_ask_immediately_llm_is_called_with_decision_block():
    llm = FakeLLM("HÀNH VI: KHÁC_THEO_KHÓA")
    p = pipe3(llm=llm)
    r = p.answer("Điều kiện tốt nghiệp là gì?")
    assert len(llm.calls) == 1 and "HÀNH VI: KHÔNG_TÌM_THẤY" in llm.calls[0][1]["content"] and "GIỐNG_NHAU" in llm.calls[0][1]["content"]
    assert r.behavior == "ask_clarify" and r.reason == "need_khoa" and r.followup["options"] == ["khóa 37 trở về trước", "khóa 38", "khóa 39 trở đi"]
    assert "khóa 37 trở về trước; khóa 38; khóa 39 trở đi" in r.answer and r.checks["version_decision"]["label"] == "different"


def test_versions_label_not_found_refuses_library_case():
    llm = FakeLLM("HÀNH VI: KHÔNG_TÌM_THẤY")
    r = pipe3(llm=llm).answer("Mượn tối đa bao nhiêu cuốn sách ở thư viện?")
    assert r.behavior == "refuse" and r.reason == "not_in_context" and r.followup is None and len(llm.calls) == 1


def test_versions_label_same_answers_and_runs_postchecks():
    chunks = [chunk("a::1", "d1", "QUY CHẾ", "Sinh viên phải hoàn thành 120 tín chỉ.", None, 37),
              chunk("b::1", "d2", "QUY CHẾ", "Sinh viên phải hoàn thành 120 tín chỉ.", 38, 38)]
    ok = "HÀNH VI: GIỐNG_NHAU\nSinh viên phải hoàn thành 120 tín chỉ [1][2]." + chr(10) + "Nguồn:" + chr(10) + "[1] QUY CHẾ" + chr(10) + "[2] QUY CHẾ"
    r = pipe3(chunks, llm=FakeLLM(ok)).answer("Cần bao nhiêu tín chỉ để tốt nghiệp?")
    assert r.behavior == "answer" and r.checks["citations"]["ok"] and r.checks["version_decision"]["label"] == "same"
    assert not r.answer.startswith("HÀNH VI")
    bad = "HÀNH VI: GIỐNG_NHAU\nSinh viên phải hoàn thành 150 tín chỉ [1]." + chr(10) + "Nguồn: [1] QUY CHẾ"
    llm = FakeLLM(bad, ok)  # số 150 không có trong context -> sinh lại 1 lần (lần sinh lại không còn nhãn: coi là câu trả lời)
    r2 = pipe3(chunks, llm=llm).answer("Cần bao nhiêu tín chỉ để tốt nghiệp?")
    assert len(llm.calls) == 2 and r2.checks["regenerations"] == 1 and not r2.answer.startswith("HÀNH VI")  # dòng nhãn không lọt vào câu trả lời


def test_unparsable_label_does_not_guess_asks_back():
    r = pipe3(llm=FakeLLM("Tối đa 25 tín chỉ [1].")).answer("Tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "ask_clarify" and r.checks["version_decision"]["label"] == "unparsed"


def test_versions_within_top5_but_not_top3_are_detected():
    cs = [chunk("a::1", "d1", "QĐ A", "1", None, 37), chunk("b::1", "d9", "QĐ B", "2"), chunk("c::1", "d8", "QĐ C", "3"),
          chunk("d::1", "d2", "QĐ A", "4", 38, 38), chunk("e::1", "d7", "QĐ E", "5")]
    llm = FakeLLM("HÀNH VI: KHÁC_THEO_KHÓA")
    assert pipe3(cs, llm=llm).answer("x?").behavior == "ask_clarify"
    assert pipe3(cs, llm=FakeLLM("Câu trả lời [1].\nNguồn: [1] a"), version_top_n=3).answer("x?").behavior == "answer"  # top-3: không phát hiện


def test_ask_clarify_config_still_asks_without_llm_and_old_prompts_fall_back():
    p = Pipeline(cfg(prompt_version="v3", multi_version="ask_clarify"), FakeRetriever(VERS), FakeLLM("x"))
    assert p.answer("x?").behavior == "ask_clarify" and p.llm.calls == []
    p2 = Pipeline(cfg(prompt_version="v2", multi_version="llm_decide"), FakeRetriever(VERS), FakeLLM("x"))  # v2 chưa có khối quyết định
    assert p2.answer("x?").behavior == "ask_clarify" and p2.llm.calls == []


def test_prompt_v3_header_rules_and_older_versions_unchanged():
    items = [{"text": "[T] a", "scope": "mọi khóa", "page_start": 3, "page_end": 4, "doc_type": "thong_bao", "date": "2024-11-13"},
             {"text": "[T] b", "scope": "khóa 38", "page_start": 7, "page_end": 7, "doc_type": "quy_che", "date": None}]
    v3 = P.build_messages("v3", "q", items)[1]["content"]
    assert "[1] (Loại: thông báo; Ngày văn bản: 13/11/2024; Phạm vi khóa: không nêu giới hạn khóa; Trang: 3–4)" in v3
    assert "[2] (Loại: quy chế; Phạm vi khóa: khóa 38; Trang: 7)" in v3
    assert "mọi khóa" not in v3.split("CÁC ĐOẠN VĂN BẢN:")[1]
    s = P.get_prompt("v3")["system"]
    for must in ("không nêu giới hạn khóa", "tuyệt đối không diễn giải thành", "MỘT đợt", "tối đa 2 ví dụ", "NƠI tra cứu", "không nói \"không tìm thấy\""):
        assert must in s, must
    assert "[1] (Phạm vi áp dụng: mọi khóa; Trang: 3–4)" in P.build_messages("v2", "q", items)[1]["content"]
    assert "Trang:" not in P.build_messages("v1", "q", items)[1]["content"]
    assert len({P.prompt_sha256(v) for v in ("v1", "v2", "v3")}) == 3
    d = P.build_messages("v3", "q", items, decide_versions=True)[1]["content"]
    assert "HÀNH VI: KHÔNG_TÌM_THẤY" in d and "KHÁC_THEO_KHÓA" in d and "GIỐNG_NHAU" in d
    assert "HÀNH VI" not in P.build_messages("v3", "q", items)[1]["content"]


def test_v3_context_header_goes_into_number_support_and_items_carry_doc_type_and_date():
    cs = [chunk("a::1", "d1", "THÔNG BÁO Lịch", "Nộp hồ sơ.", None, None)]
    cs[0]["payload"].update({"doc_type": "thong_bao", "issued_date": "2024-11-13"})
    llm = FakeLLM("Thông báo ngày 13/11/2024 yêu cầu nộp hồ sơ [1]." + chr(10) + "Nguồn: [1] THÔNG BÁO Lịch, trang 1")
    r = Pipeline(cfg(prompt_version="v3", multi_version="llm_decide"), FakeRetriever(cs), llm).answer("Nộp hồ sơ khi nào?")
    assert r.behavior == "answer" and r.checks["numbers"]["unsupported_numbers"] == []  # ngày trong tiêu đề đoạn là căn cứ hợp lệ
    assert "Ngày văn bản: 13/11/2024" in llm.calls[0][1]["content"]


# ------------------------------------------------------------------------------------------------ v4
def pipe4(chunks=ONE, llm=None, groups=None, **over):
    base = {"prompt_version": "v4", "multi_version": "llm_decide", "version_top_n": 5}
    base.update(over)
    return Pipeline(cfg(**base), FakeRetriever(chunks), llm or FakeLLM(GOOD), groups=groups if groups is not None else {})


def test_older_prompt_versions_are_unchanged_milestones():
    """v1-v3 là mốc số liệu cho báo cáo: sha256 không được đổi."""
    assert P.prompt_sha256("v1").startswith("83e630919f0a")
    assert P.prompt_sha256("v2").startswith("a323feb8b7ef")
    assert P.prompt_sha256("v3").startswith("3a0367af096d")
    assert len({P.prompt_sha256(v) for v in ("v1", "v2", "v3", "v4")}) == 4


def test_prompt_v4_rules_labels_and_fewshot_are_generic():
    s = P.get_prompt("v4")["system"]
    for must in ("DÒNG ĐẦU TIÊN", "HÀNH VI: TRẢ_LỜI", "HÀNH VI: KHÔNG_TÌM_THẤY", "trường / đơn vị khác Trường Đại học Thăng Long",
                 "kể cả khi các đoạn nói về chủ đề gần giống hoặc khác nhau theo khóa", "Mỗi ý, mỗi gạch đầu dòng đều phải kèm trích dẫn",
                 "Mọi ý có con số bắt buộc có [k]", "TỐI ĐA 2 ví dụ", "NƠI tra cứu", "Ví dụ A.", "Ví dụ B."):
        assert must in s, must
    low = s.lower()
    for smoke in ("lịch thi", "học phí học lại", "ae321", "thư viện", "thời tiết", "chuyển ngành", "kinh tế quốc dân", "tín chỉ một học kỳ"):
        assert smoke not in low, smoke  # ví dụ few-shot CHUNG, không lấy nguyên câu smoke
    assert "không nêu giới hạn khóa" in s and "tuyệt đối không diễn giải" in s


def test_version_decision_v4_has_general_rule_v3_does_not():
    items = [{"text": "[T] a", "scope": "khóa 38", "doc_type": "quy_che", "date": None}]
    d4 = P.build_messages("v4", "q", items, decide_versions=True)[1]["content"]
    assert "QUY TẮC CHUNG" in d4 and "trường / đơn vị khác Trường Đại học Thăng Long" in d4 and "kể cả khi các đoạn khác nhau theo khóa" in d4
    d3 = P.build_messages("v3", "q", items, decide_versions=True)[1]["content"]
    assert "QUY TẮC CHUNG" not in d3


def test_v4_label_answer_strips_label_and_not_found_refuses_regardless_of_wording():
    ok = "HÀNH VI: TRẢ_LỜI\nHọc phí học lại là 650.000 đồng mỗi tín chỉ [1]." + chr(10) + "Nguồn: [1] QUY ĐỊNH, trang 1"
    r = pipe4(llm=FakeLLM(ok)).answer("Học phí học lại?")
    assert r.behavior == "answer" and not r.answer.startswith("HÀNH VI") and r.checks["answer_label"] == "answer"
    # KHÔNG_TÌM_THẤY: refuse dù mô hình không viết câu "không tìm thấy" và dù có mục Nguồn
    nf = "HÀNH VI: KHÔNG_TÌM_THẤY\nXin lỗi.\nNguồn:\n[1] QUY ĐỊNH"
    llm = FakeLLM(nf)
    r2 = pipe4(llm=llm).answer("Học phí trường khác?")
    assert r2.behavior == "refuse" and r2.reason == "not_in_context" and len(llm.calls) == 1 and r2.checks["answer_label"] == "not_found"


def test_v4_unparsed_label_falls_back_to_text_heuristics():
    r = pipe4(llm=FakeLLM("Học phí học lại là 650.000 đồng mỗi tín chỉ [1]." + chr(10) + "Nguồn: [1] x")).answer("Học phí học lại?")
    assert r.behavior == "answer" and r.checks["answer_label"] == "unparsed"
    r2 = pipe4(llm=FakeLLM("Mình không tìm thấy thông tin này trong các văn bản.")).answer("Học phí học lại?")
    assert r2.behavior == "refuse" and r2.reason == "not_in_context"


def test_v4_regeneration_with_label_does_not_leak_label():
    first = "HÀNH VI: TRẢ_LỜI\nHọc phí là 650.000 đồng [9]."
    second = "HÀNH VI: TRẢ_LỜI\nHọc phí học lại là 650.000 đồng mỗi tín chỉ [1]." + chr(10) + "Nguồn: [1] x"
    llm = FakeLLM(first, second)
    r = pipe4(llm=llm).answer("Học phí học lại?")
    assert r.behavior == "answer" and len(llm.calls) == 2 and not r.answer.startswith("HÀNH VI") and r.checks["regenerations"] == 1


def test_v4_decide_flow_accepts_tra_loi_as_same():
    chunks = [chunk("a::1", "d1", "QUY CHẾ", "Cần 120 tín chỉ.", None, 37), chunk("b::1", "d2", "QUY CHẾ", "Cần 120 tín chỉ.", 38, 38)]
    ok = "HÀNH VI: TRẢ_LỜI\nCần 120 tín chỉ [1][2]." + chr(10) + "Nguồn: [1] QUY CHẾ"
    r = pipe4(chunks, llm=FakeLLM(ok)).answer("Cần bao nhiêu tín chỉ?")
    assert r.behavior == "answer" and r.checks["citations"]["ok"]


# ------------------------------------------------------------------------------------------------ nhóm phiên bản (version_groups.yaml)
def test_version_groups_loaded_from_real_config_and_doc_meta():
    from rag.generation import versions as V
    g = V.load_groups()["quy_che_dao_tao"]["versions"]
    assert [(v["so_hieu"], v["label"], v["status"]) for v in g] == [("24081901", "khóa 37 trở về trước", "hieu_luc"), ("25091102", "khóa 38", "hieu_luc"),
                                                                     ("26082003", "khóa 39 trở đi", "hieu_luc")]


def test_ask_back_lists_all_effective_versions_of_group_not_only_top5():
    groups = {"qc": {"ten": "Quy chế", "versions": [
        {"doc_id": "d1", "so_hieu": "A", "khoa_tu": None, "khoa_den": 37, "status": "hieu_luc", "label": "khóa 37 trở về trước"},
        {"doc_id": "d2", "so_hieu": "B", "khoa_tu": 38, "khoa_den": 38, "status": "hieu_luc", "label": "khóa 38"},
        {"doc_id": "d3", "so_hieu": "C", "khoa_tu": 39, "khoa_den": 99, "status": "hieu_luc", "label": "khóa 39 trở đi"},
        {"doc_id": "d0", "so_hieu": "Z", "khoa_tu": 30, "khoa_den": 33, "status": "het_hieu_luc", "label": "khóa 30 đến 33"}]}}
    top5 = [chunk("b::1", "d2", "QUY CHẾ", "x", 38, 38), chunk("c::1", "d3", "QUY CHẾ", "y", 39, 99)]  # top-5 chỉ có 2 phiên bản
    for over in ({"multi_version": "ask_clarify"}, {}):
        llm = FakeLLM("HÀNH VI: KHÁC_THEO_KHÓA")
        r = pipe4(top5, llm=llm, groups=groups, **over).answer("Tối đa bao nhiêu tín chỉ?")
        assert r.behavior == "ask_clarify" and r.followup["options"] == ["khóa 37 trở về trước", "khóa 38", "khóa 39 trở đi"]  # đủ 3, bỏ bản hết hiệu lực
        assert "khóa 37 trở về trước; khóa 38; khóa 39 trở đi" in r.answer and [v["so_hieu"] for v in r.followup["versions"]] == ["A", "B", "C"]
    from rag.generation import versions as V
    other = V.clarify_options([{"khoa_tu": 38, "khoa_den": 38, "doc_ids": ["khac"]}], groups)  # không thuộc nhóm: dùng đúng phiên bản phát hiện
    assert [o["label"] for o in other] == ["khóa 38"]


# ------------------------------------------------------------------------------------------------ citation_coverage, ý có số thiếu [k]
def test_citation_coverage_metric():
    full = "- Ý một đầy đủ nội dung [1].\n- Ý hai đầy đủ nội dung [2].\nNguồn:\n[1] a\n[2] b"
    assert G.citation_coverage(full)["coverage"] == 1.0
    half = "Các điều kiện gồm:\n- Ý một có trích dẫn đầy đủ [1].\n- Ý hai không có trích dẫn nào cả.\nNguồn: [1] a"
    c = G.citation_coverage(half)
    assert c["coverage"] == 0.5 and c["n_items"] == 2 and c["n_cited"] == 1 and len(c["uncited"]) == 1  # dòng dẫn nhập kết thúc ":" không tính
    assert G.citation_coverage("Ngắn")["coverage"] == 1.0
    assert G.uncited_numeric_items("- Học phí là 650.000 đồng mỗi tín chỉ.\n- Ý khác không số liệu nào cả nhé.\n- Có [1] và 25 tín chỉ [1].") == ["Học phí là 650.000 đồng mỗi tín chỉ."]


def test_numeric_item_without_citation_triggers_one_regeneration_but_low_coverage_alone_does_not():
    bad = "- Học phí học lại là 650.000 đồng mỗi tín chỉ.\n- Điểm cần đạt là 4,0 [1].\nNguồn: [1] QUY ĐỊNH"
    good = "- Học phí học lại là 650.000 đồng mỗi tín chỉ [1].\n- Điểm cần đạt là 4,0 [1].\nNguồn: [1] QUY ĐỊNH"
    llm = FakeLLM(bad, good)
    r = Pipeline(cfg(), FakeRetriever(ONE), llm).answer("Học phí học lại?")
    assert len(llm.calls) == 2 and r.checks["regenerations"] == 1 and "thiếu trích dẫn [k]" in llm.calls[1][-1]["content"]
    assert r.checks["citation_coverage"]["coverage"] == 1.0 and r.checks["uncited_numeric_items"] == []
    # chỉ thiếu [k] ở ý KHÔNG có số: không sinh lại, chỉ ghi metric
    only_low = "- Học phí học lại là 650.000 đồng mỗi tín chỉ [1].\n- Bạn nên kiểm tra kỹ trước khi đăng ký môn.\nNguồn: [1] QUY ĐỊNH"
    llm2 = FakeLLM(only_low)
    r2 = Pipeline(cfg(), FakeRetriever(ONE), llm2).answer("Học phí học lại?")
    assert len(llm2.calls) == 1 and r2.checks["regenerations"] == 0 and r2.checks["citation_coverage"]["coverage"] == 0.5
    # còn thiếu sau lần sinh lại duy nhất: không sinh lần 2, giữ câu trả lời và ghi lại
    llm3 = FakeLLM(bad, bad)
    r3 = Pipeline(cfg(), FakeRetriever(ONE), llm3).answer("Học phí học lại?")
    assert len(llm3.calls) == 2 and r3.behavior == "answer" and len(r3.checks["uncited_numeric_items"]) == 1


def test_metrics_log_written_without_question_text(tmp_path):
    import json
    log = tmp_path / "m" / "metrics.jsonl"
    r = Pipeline(cfg(metrics_log=log), FakeRetriever(ONE), FakeLLM(GOOD)).answer("Học phí học lại bí mật?")
    rec = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert rec["behavior"] == "answer" and rec["citation_coverage"] == 1.0 and rec["calls"] == 1 and rec["prompt"] == "v1" and len(rec["q_sha"]) == 12
    assert "bí mật" not in log.read_text(encoding="utf-8") and r.behavior == "answer"
    Pipeline(cfg(metrics_log=log), FakeRetriever(ONE), FakeLLM(GOOD)).answer("Điểm của sinh viên Nguyễn Văn An là bao nhiêu?")  # câu bị chặn cũng có metric
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


# ------------------------------------------------------------------------------------------------ warm-up
def test_warmup_reports_steps_and_never_raises():
    p = Pipeline(cfg(), FakeRetriever(ONE), FakeLLM(GOOD))
    w = p.warmup()
    assert "total" in w and "tokenizer_bm25" in w and isinstance(w["tokenizer_bm25"], float) and "tiktoken" in w
    assert "qdrant_bm25_query" in w  # FakeRetriever không có client: ghi lỗi nhưng không raise
    assert "reranker" not in w  # mode hybrid: không nạp reranker
    p2 = Pipeline(cfg(retrieval={"config": "c2", "mode": "hybrid_rerank"}), FakeRetriever(ONE), FakeLLM(GOOD))
    assert "reranker" in p2.warmup()


def test_warmup_is_separate_from_answer_timings():
    p = Pipeline(cfg(), FakeRetriever(ONE), FakeLLM(GOOD))
    p.warmup()
    r = p.answer("Học phí học lại?")
    assert "warmup" not in r.timings and "total" in r.timings


# ------------------------------------------------------------------------------------------------ v5_json_quote
import json as _json


def j(tl=True, q="Tối đa 25 tín chỉ", kk=False):
    return _json.dumps({"tra_loi_duoc": tl, "trich_dan": q, "khac_theo_khoa": kk}, ensure_ascii=False)


def pipe5(llm, **over):
    return pipe4(VERS, llm, groups={}, version_decision="v5_json_quote", **over)


ANS5 = "HÀNH VI: TRẢ_LỜI" + chr(10) + "- Tối đa 25 tín chỉ [1]." + chr(10)*2 + "Nguồn:" + chr(10) + "[1] QUYẾT ĐỊNH Ban hành Quy chế đào tạo, trang 1-2"


def test_v5_fuzzy_is_default_and_v4_text_kept_as_baseline():
    from rag.generation.llm import llm_config
    assert llm_config()["version_decision"] == "v5_json_quote" and llm_config()["version_decision_quote_match"] == "fuzzy"


def test_v5_schema_is_strict_three_fields_in_order():
    s = P.DECISION_V5_SCHEMA["json_schema"]
    assert s["strict"] is True and s["schema"]["additionalProperties"] is False
    assert list(s["schema"]["properties"]) == ["tra_loi_duoc", "trich_dan", "khac_theo_khoa"] and s["schema"]["required"] == list(s["schema"]["properties"])
    assert "TRỰC TIẾP" in P.DECISION_V5_SYSTEM and "khác Trường Đại học Thăng Long" in P.DECISION_V5_SYSTEM


def test_v5_fabricated_quote_refuses():
    llm = FakeLLM(j(q="Sinh viên được mượn tối đa 10 cuốn sách"))
    r = pipe5(llm).answer("Mượn tối đa bao nhiêu cuốn sách?")
    assert r.behavior == "refuse" and r.reason == "quote_not_in_context" and len(llm.calls) == 1
    assert llm.kwargs[0]["max_tokens"] == 120 and llm.kwargs[0]["response_format"]["json_schema"]["strict"] is True


def test_v5_empty_quote_with_true_refuses():
    assert pipe5(FakeLLM(j(q=""))).answer("Tối đa bao nhiêu tín chỉ?").reason == "quote_not_in_context"


def test_v5_real_quote_same_goes_on_to_normal_answer_with_v4_prompt():
    llm = FakeLLM(j(q="Điều 10.  Tối đa 25" + chr(10) + "tín chỉ"), ANS5)  # khác khoảng trắng/xuống dòng vẫn là chuỗi con sau chuẩn hóa
    r = pipe5(llm).answer("Tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "answer" and r.checks["version_decision"]["quote_ok"] is True and len(llm.calls) == 2
    assert "dòng ĐẦU TIÊN" not in llm.calls[1][1]["content"] and "HÀNH VI: KHÁC_THEO_KHÓA" not in llm.calls[1][1]["content"]  # không còn khối quyết định v4_text
    assert r.usage["calls"] == 2 if "calls" in r.usage else True


def test_v5_different_by_khoa_asks_back_with_versions():
    llm = FakeLLM(j(kk=True))
    r = pipe5(llm).answer("Tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "ask_clarify" and r.reason == "need_khoa" and len(llm.calls) == 1 and r.followup["type"] == "khoa"


def test_v5_not_answerable_refuses_without_second_call():
    llm = FakeLLM(j(tl=False, q=""))
    r = pipe5(llm).answer("Học phí Trường Đại học Kinh tế Quốc dân?")
    assert r.behavior == "refuse" and r.reason == "not_in_context" and len(llm.calls) == 1


@pytest.mark.parametrize("bad", ["không phải json", '{"tra_loi_duoc": true, "trich_dan": "Tối đa 25 tín chỉ"}', '{"tra_loi_duoc": "true", "trich_dan": "x", "khac_theo_khoa": false}',
                                 "[]", ""])
def test_v5_bad_json_asks_back(bad):
    r = pipe5(FakeLLM(bad)).answer("Tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "ask_clarify" and r.checks["version_decision"]["json"] == "invalid"


def test_v5_not_used_when_single_version_or_khoa_known():
    llm = FakeLLM(GOOD)
    r = pipe4(ONE, llm, version_decision="v5_json_quote").answer("Học phí học lại là bao nhiêu?")
    assert r.behavior == "answer" and len(llm.calls) == 1 and "mode" not in r.checks.get("version_decision", {})


def test_v4_text_still_works_unchanged_when_selected():
    llm = FakeLLM("HÀNH VI: KHÁC_THEO_KHÓA")
    r = pipe4(VERS, llm, groups={}, version_decision="v4_text").answer("Tối đa bao nhiêu tín chỉ?")
    assert r.behavior == "ask_clarify" and len(llm.calls) == 1 and "response_format" not in llm.kwargs[0]


# ------------------------------------------------------------------------------------------------ v5 quote_match fuzzy
def test_quote_match_fuzzy_paraphrase_passes_fabricated_number_fails():
    ctx = ["Điều 10. Sinh viên được đăng ký tối đa 18 tín chỉ trong một học kỳ chính, không kể học phần Giáo dục thể chất."]
    ok = G.quote_match("được đăng ký tối đa 18 tín chỉ", ctx, "fuzzy", 90)  # diễn đạt lại nhẹ (bỏ chủ ngữ, không hoa)
    assert ok["ok"] and ok["mode"] == "fuzzy" and ok["chunk"] == 1 and ok["score"] >= 90 and ok["numbers_ok"] is True
    assert G.quote_match("Sinh viên được đăng ký tối đa 18 tín chỉ.", ctx, "fuzzy", 90)["ok"]  # khác hoa/dấu câu
    assert not G.quote_match("được đăng ký tối đa 24 tín chỉ", ctx, "fuzzy", 90)["ok"]  # số không có trong chunk -> không qua, dù điểm cao
    assert G.quote_match("được đăng ký tối đa 24 tín chỉ", ctx, "fuzzy", 90)["numbers_ok"] is False
    assert not G.quote_match("Sinh viên được mượn tối đa mười cuốn sách ở thư viện", ctx, "fuzzy", 90)["ok"]
    assert not G.quote_match("", ctx, "fuzzy", 90)["ok"]
    # exact vẫn nghiêm ngặt: cùng câu diễn đạt lại không qua
    assert not G.quote_match("Được đăng ký tối đa 18 tín chỉ.", ctx, "exact")["ok"] and G.quote_match("đăng ký tối đa 18 tín chỉ", ctx, "exact")["ok"]


def test_quote_match_fuzzy_reports_best_chunk():
    ctx = ["Học phí học lại là 650.000 đồng.", "Tối đa 25 tín chỉ một học kỳ."]
    r = G.quote_match("tối đa 25 tín chỉ", ctx, "fuzzy", 90)
    assert r["ok"] and r["chunk"] == 2 and r["score"] == 100.0


def test_v5_pipeline_fuzzy_mode_accepts_light_paraphrase_and_logs_score():
    quote = "điều 10 tối đa 25 tín chỉ"  # nguyên văn là "Điều 10. Tối đa 25 tín chỉ." (khác hoa/dấu câu)
    llm = FakeLLM(j(q=quote), ANS5)
    r = pipe5(llm, version_decision_quote_match="fuzzy").answer("Tối đa bao nhiêu tín chỉ?")
    qm = r.checks["version_decision"]["quote_match"]
    assert qm["mode"] == "fuzzy" and qm["chunk"] >= 1 and qm["score"] >= 90 and r.checks["version_decision"]["quote_ok"] is True
    r2 = pipe5(FakeLLM(j(q="điều 10 tối đa 31 tín chỉ")), version_decision_quote_match="fuzzy").answer("Tối đa bao nhiêu tín chỉ?")
    assert r2.reason == "quote_not_in_context"
    r3 = pipe5(FakeLLM(j(q=quote))).answer("Tối đa bao nhiêu tín chỉ?")  # mặc định exact: diễn đạt lại không qua
    assert r3.reason == "quote_not_in_context" and r3.checks["version_decision"]["quote_match"]["mode"] == "exact"


def test_quote_match_defaults_in_config():
    from rag.generation.llm import llm_config
    c = llm_config()
    assert c["version_decision_quote_match"] == "fuzzy" and c["quote_fuzzy_threshold"] == 90


def test_gate_dense_or_bm25_below_threshold_refuses():
    rf = {"min_dense_cosine": 0.4640, "min_bm25": 18.04, "min_rerank_logit": None}
    assert pipe(refusal=rf, retr_kw={"dense": 0.60, "bm25": 20.0}).answer("Học phí học lại?").behavior == "answer"
    r = pipe(refusal=rf, retr_kw={"dense": 0.60, "bm25": 10.0}).answer("Học phí học lại?")  # bm25 thấp, cosine cao: HOẶC -> refuse
    assert r.behavior == "refuse" and r.reason == "low_score"
    assert pipe(refusal=rf, retr_kw={"dense": 0.40, "bm25": 30.0}).answer("Học phí học lại?").reason == "low_score"
    assert pipe(refusal={**rf, "min_bm25": None}, retr_kw={"dense": 0.60, "bm25": 1.0}).answer("Học phí học lại?").behavior == "answer"  # null = tắt


# q0069 (lỗi đã biết): "Tiếng Anh" từng bị coi là họ tên. Mã học phần và "em khóa NN" không phải dữ liệu cá nhân.
Q0069 = ("Em khóa 38 ngành Logistics và Quản lý chuỗi cung ứng, nếu đăng ký học lại học phần Tiếng Anh trong logistics "
         "năm học 2025-2026 thì học phí là bao nhiêu ạ?")


@pytest.mark.parametrize("q", [
    Q0069,
    "Em khóa 38 học lại học phần LSM1415 thì học phí bao nhiêu?",
    "Học phí học phần LSM1415 Tiếng Anh trong Logistics cho em khóa 38?",
    "Em Khóa 38, mã học phần CS101 học phí thế nào?",
    "Kết quả học tập em khóa 38 được xếp loại thế nào?",
    "Học phí ngành Ngôn Ngữ Anh khóa 38 là bao nhiêu?",
    "Điểm học phần Giải Tích tính thế nào?",
    "Lịch thi môn Kỹ Thuật Lập Trình khi nào?",
    "Học bổng cho sinh viên Tiếng Trung xét ra sao?",
    "Nộp hồ sơ du học Nhật Bản ở đâu?",
    "Hồ sơ chuyển ngành nộp ở Phòng Tiếp Sinh Viên đúng không?",
])
def test_course_codes_subject_names_and_cohort_are_not_personal(q):
    assert G.is_personal_query(q) == (False, "")


@pytest.mark.parametrize("q", [
    "Điểm của Nguyễn Văn An lớp mình bao nhiêu?",
    "Mã SV A12345 của em bị cảnh báo học tập không?",
    "Mã SV A12345 của em, cho em xin thông tin với",
    "mssv của em là a12345, xem giúp em",
    "A12345 học phí còn nợ bao nhiêu?",
    "Mã sinh viên: A12345 điểm bao nhiêu",
    "Cho em xem hồ sơ của Nguyễn Văn An",
    "Hồ sơ bạn Trần Thị Bình đã nộp chưa?",
    "bạn Minh Anh điểm bao nhiêu",
    "Điểm môn Nguyễn Văn An được mấy?",
    "Học phí học phần Tiếng Anh của Nguyễn Văn An là bao nhiêu?",
    "Điểm của em khóa 38 là bao nhiêu?",
    "Cho em xem điểm của em",
])
def test_student_code_and_named_person_are_still_blocked(q):
    assert G.is_personal_query(q)[0] is True

