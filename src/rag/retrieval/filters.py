"""Bộ lọc mặc định + theo câu hỏi. Tái sử dụng qdrant_store.build_filter (IsNullCondition, khoa_matches); KHÔNG viết lại logic khóa."""
from __future__ import annotations

from qdrant_client import models

from rag.embedding.qdrant_store import build_filter
from rag.retrieval.query_parser import ParsedQuery


def _bac_condition(bacs: list[str]) -> models.FieldCondition:
    """MatchAny hoạt động cho cả payload chuỗi lẫn mảng (bac_dao_tao là danh sách): trúng khi BẤT KỲ phần tử nào nằm trong `bacs`."""
    return models.FieldCondition(key="bac_dao_tao", match=models.MatchAny(any=list(bacs)))


def build_filters(pq: ParsedQuery, defaults: dict) -> tuple[models.Filter | None, dict]:
    """Trả (filter Qdrant, dict bộ lọc đã áp dụng để hiển thị/debug). Nhiều khóa -> chunk khớp BẤT KỲ khóa nào.
    Bậc: từ chữ trong câu hỏi -> MatchAny([bậc, dai_hoc]) (nới); từ user_ctx -> MatchAny([bậc]) (chặt); không có -> mặc định (vd ["dai_hoc"])."""
    status, in_scope = defaults.get("status"), defaults.get("in_scope")
    d = defaults.get("bac_dao_tao")
    bacs = pq.bac_filter or ([d] if isinstance(d, str) else list(d or []))
    ks = pq.khoa_list
    applied = {"status": status, "in_scope": in_scope, "bac_dao_tao": bacs, "khoa": pq.khoa,
               "nguon": {"bac_dao_tao": pq.bac_source, "khoa": pq.flags.get("khoa")}}
    base = build_filter(status, in_scope, khoa=ks[0] if len(ks) == 1 else None, bac_dao_tao=None)
    must = list(base.must) if base else []
    if bacs:
        must.append(_bac_condition(bacs))
    if len(ks) > 1:
        must.append(models.Filter(should=[build_filter(None, None, khoa=k) for k in ks]))
    return (models.Filter(must=must) if must else None), applied
