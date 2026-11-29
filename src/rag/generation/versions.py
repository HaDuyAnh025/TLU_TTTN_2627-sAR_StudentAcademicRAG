"""Nhóm phiên bản của cùng một văn bản (configs/version_groups.yaml) + phạm vi khóa/trạng thái từ configs/doc_meta.yaml."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml

from rag.config import CONFIG_DIR
from rag.generation.prompts import scope_label


def load_groups(groups_path: Path | None = None, meta_path: Path | None = None) -> dict[str, dict]:
    """{tên nhóm: {ten, versions: [{doc_id, so_hieu, khoa_tu, khoa_den, status, label}]}}. Thiếu file nhóm -> {}.
    Kết quả được cache theo (đường dẫn, mtime) vì doc_meta.yaml lớn."""
    gp = Path(groups_path or CONFIG_DIR / "version_groups.yaml")
    if not gp.exists():
        return {}
    mp = Path(meta_path or CONFIG_DIR / "doc_meta.yaml")
    return _load(str(gp), gp.stat().st_mtime_ns, str(mp), mp.stat().st_mtime_ns)


@lru_cache(maxsize=4)
def _load(gp_s: str, _gm: int, mp_s: str, _mm: int) -> dict[str, dict]:
    gp, mp = Path(gp_s), Path(mp_s)
    raw = (yaml.safe_load(gp.read_text(encoding="utf-8")) or {}).get("groups") or {}
    docs = (yaml.load(mp.read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}).get("docs") or {}  # doc_meta.yaml lớn: dùng loader C
    out = {}
    for name, g in raw.items():
        vs = []
        for v in g.get("versions") or []:
            m = docs.get(v["doc_id"]) or {}
            vs.append({"doc_id": v["doc_id"], "so_hieu": v.get("so_hieu"), "khoa_tu": m.get("khoa_tu"), "khoa_den": m.get("khoa_den"),
                       "status": m.get("status", "hieu_luc"), "label": scope_label(m.get("khoa_tu"), m.get("khoa_den"))})
        out[name] = {"ten": g.get("ten", name), "versions": vs}
    return out


def clarify_options(detected: list[dict], groups: dict[str, dict]) -> list[dict]:
    """Danh sách phiên bản để hỏi lại khóa. Nếu các phiên bản phát hiện (từ top-N) thuộc một nhóm: liệt kê ĐỦ các phiên bản CÒN HIỆU LỰC của nhóm
    (sắp theo khóa); nếu không thuộc nhóm nào: dùng đúng các phiên bản phát hiện. Mỗi phần tử {label, doc_id?, so_hieu?}."""
    ids = {d for v in detected for d in v.get("doc_ids", [])}
    for g in groups.values():
        if ids & {v["doc_id"] for v in g["versions"]}:
            vs = [v for v in g["versions"] if v.get("status", "hieu_luc") == "hieu_luc"]
            vs.sort(key=lambda v: v["khoa_tu"] if v["khoa_tu"] is not None else -1)
            return [{"label": v["label"], "doc_id": v["doc_id"], "so_hieu": v.get("so_hieu"), "group": g["ten"]} for v in vs]
    return [{"label": scope_label(v["khoa_tu"], v["khoa_den"]), "doc_ids": v.get("doc_ids")} for v in detected]
