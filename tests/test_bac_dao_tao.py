"""bac_dao_tao là danh sách: yaml cũ ghi một chuỗi vẫn được nhận; giá trị phải thuộc enum; không được rỗng."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from rag.chunking.metadata import ChunkMeta, DocMeta


def _dm(bac):
    return DocMeta(doc_id="a", file="a.pdf", doc_type="thong_bao", title="t", bac_dao_tao=bac)


def test_string_is_normalized_to_one_element_list():
    assert _dm("dai_hoc").bac_dao_tao == ["dai_hoc"]
    assert _dm(["dai_hoc", "vua_lam_vua_hoc", "dai_hoc"]).bac_dao_tao == ["dai_hoc", "vua_lam_vua_hoc"]


def test_invalid_or_empty_value_is_rejected():
    for bad in ("khong_co", ["dai_hoc", "x"], []):
        with pytest.raises(ValidationError):
            _dm(bad)


def test_chunk_meta_accepts_list_and_catalog_filters_by_any_bac():
    cm = ChunkMeta(doc_id="a", doc_type="thong_bao", bac_dao_tao=["dai_hoc", "lien_thong"], char_start=0, char_end=1)
    assert cm.bac_dao_tao == ["dai_hoc", "lien_thong"]
    from rag.chunking.programs import Catalog
    cat = Catalog([{"ma": "7340301", "ten": "Kế toán", "bac_dao_tao": "dai_hoc", "aliases": []},
                   {"ma": "8340301", "ten": "Kế toán", "bac_dao_tao": "sau_dai_hoc", "aliases": []}])
    assert cat.resolve("Kế toán", None, ["dai_hoc", "lien_thong"]).ma == "7340301"
    assert cat.resolve("Kế toán", None, "sau_dai_hoc").ma == "8340301"
