"""Mốc thời gian trong câu hỏi -> boost RRF (không lọc cứng)."""
from rag.retrieval import time_anchor as TA


def test_extract_anchors():
    a = TA.extract("Em đăng ký thi lại HK2 nhóm 1 năm học 2024-2025 thì khi nào có phiếu dự thi?")
    assert a["nam_hoc"] == (2024, 2025) and a["hoc_ky"] == ["hk2"] and a["nhom"] == [1] and not a["ngay"]
    a = TA.extract("đợt thu lệ phí từ 16/10 đến 20/10/2024 thì mức phí là bao nhiêu")
    assert (16, 10, None) in a["ngay"] and (20, 10, 2024) in a["ngay"]
    a = TA.extract("Thông báo tháng 3/2025 và tháng 11 về học phí")
    assert (3, 2025) in a["thang_nam"] and (11, None) in a["thang_nam"]
    a = TA.extract("văn bản ngày 05 tháng 9 năm 2025")
    assert a["ngay"] == [(5, 9, 2025)]
    assert not TA.has_anchor(TA.extract("Học phần AE321 bao nhiêu tín chỉ?"))
    assert not TA.extract("năm học 2025 - 2026")["ngay"]  # "2025/2026" không bị hiểu thành ngày/tháng


def test_matches_title_and_date():
    p = {"title": "THÔNG BÁO Đăng ký thi lại học kỳ II, nhóm 1, năm học 2024 - 2025", "issued_date": "2025-03-07", "posted_date": None}
    assert TA.matches(TA.extract("thi lại học kỳ 2 năm học 2024-2025"), p)
    assert TA.matches(TA.extract("nhóm 1"), p) and not TA.matches(TA.extract("nhóm 2"), p)
    assert TA.matches(TA.extract("thông báo tháng 3/2025"), p) and not TA.matches(TA.extract("thông báo tháng 4/2025"), p)
    assert TA.matches(TA.extract("văn bản ngày 7/3/2025"), p) and not TA.matches(TA.extract("ngày 8/3/2025"), p)
    assert TA.matches(TA.extract("năm học 2025-2026"), {"title": "x năm học 2025 – 2026"}) and not TA.matches(TA.extract("năm học 2025-2026"), p)


def test_boost_reorders_without_filtering():
    a = TA.extract("năm học 2025-2026")
    ranked = [{"chunk_id": "a", "rrf": 0.0160, "payload": {"title": "học phí năm học 2024 - 2025"}},
              {"chunk_id": "b", "rrf": 0.0150, "payload": {"title": "học phí năm học 2025 - 2026"}},
              {"chunk_id": "c", "rrf": 0.0100, "payload": {"title": "khác"}}]
    out, n = TA.boost(ranked, a, 1.2)
    assert n == 1 and [c["chunk_id"] for c in out] == ["b", "a", "c"] and abs(out[0]["rrf"] - 0.018) < 1e-9 and len(out) == 3  # không loại chunk nào
    same, n0 = TA.boost(ranked, TA.extract("Học phí học lại là bao nhiêu"), 1.2)
    assert n0 == 0 and [c["chunk_id"] for c in same] == ["a", "b", "c"]
