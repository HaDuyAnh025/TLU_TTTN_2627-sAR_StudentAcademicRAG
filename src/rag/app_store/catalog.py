"""Danh mục tài liệu cho API (chỉ ĐỌC): doc_meta.yaml + bộ chunk C2 đóng băng + báo cáo PII. Không ghi vào dữ liệu, không chunk/index.

Dùng cho: GET /api/admin/documents*, /chunks, /api/files/{doc_id} (chặn tài liệu có dữ liệu cá nhân / ngoài phạm vi), trích dẫn (tiêu đề, loại nguồn).
"""
from __future__ import annotations

import csv
import json
import mimetypes
from pathlib import Path
from urllib.parse import urlparse

FILE_EXT = {".pdf": "PDF", ".docx": "PDF", ".doc": "PDF", ".png": "Ảnh", ".jpg": "Ảnh", ".jpeg": "Ảnh"}
CATEGORIES = ("quy_che", "ctdt", "quy_trinh", "ke_hoach", "hoc_phi", "hoc_bong", "mon_thay_the", "lien_he", "lich_thi", "tkb", "thong_bao", "khac")


def breadcrumb(embed_text: str) -> str:
    if embed_text.startswith("["):
        i = embed_text.find("] ")
        if i > 0:
            return embed_text[1:i]
    return embed_text[:80]


def public_url(meta: dict, hosts) -> str | None:
    """URL công khai đầu tiên của tài liệu có host thuộc `hosts` (tránh chuyển hướng tới nơi không kiểm soát)."""
    for u in [meta.get("source_url"), *(meta.get("source_urls") or [])]:
        if not u:
            continue
        p = urlparse(u)
        if p.scheme in ("http", "https") and (p.hostname or "").lower() in {h.lower() for h in hosts}:
            return u
    return None


class Catalog:
    def __init__(self, meta: dict[str, dict], chunks_by_doc: dict[str, list[dict]], pii_docs: set[str], raw_dir: Path | str, public_hosts=("thanglong.edu.vn",),
                 frozen_date: str = "", indexed_docs: set[str] | None = None) -> None:
        self.meta, self.chunks_by_doc, self.pii_docs = meta, chunks_by_doc, set(pii_docs)
        self.raw_dir, self.public_hosts, self.frozen_date = Path(raw_dir), tuple(public_hosts), frozen_date
        self.indexed_docs = indexed_docs   # None: coi mọi doc có chunk là đã index
        self.chunk_by_id = {c["chunk_id"]: c for cs in chunks_by_doc.values() for c in cs}

    # ------------------------------------------------------------------ nạp từ file thật
    @classmethod
    def load(cls, cfg: dict, root: Path, indexed_docs: set[str] | None = None) -> "Catalog":
        import yaml
        raw = yaml.load((root / "configs" / "doc_meta.yaml").read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}
        meta = raw.get("docs") or {}
        chunks: dict[str, list[dict]] = {}
        with (root / cfg["chunks_dir"] / "c2_chunks.jsonl").open(encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                m = r["metadata"]
                if not m.get("in_scope", True):
                    continue
                chunks.setdefault(m["doc_id"], []).append({
                    "chunk_id": r["chunk_id"], "doc_id": m["doc_id"], "page": m.get("page_start") or 1, "page_end": m.get("page_end") or m.get("page_start") or 1,
                    "loc": breadcrumb(r["embed_text"]), "tokens": r.get("n_tokens") or 0, "is_table": bool(m.get("is_table")), "text": r["content"]})
        pii: set[str] = set()
        rep = root / cfg["pii_report"]
        if rep.exists():
            with rep.open(encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    try:
                        if float(row.get("excluded_pii") or 0) > 0:
                            pii.add(row["doc_id"])
                    except (ValueError, KeyError):
                        continue
        return cls(meta, chunks, pii, root / cfg["raw_files_dir"], cfg.get("public_hosts", ["thanglong.edu.vn"]), str(cfg.get("frozen_date", "")), indexed_docs)

    # ------------------------------------------------------------------ tra cứu
    def title(self, doc_id: str, fallback: str = "") -> str:
        m = self.meta.get(doc_id) or {}
        return m.get("title") or m.get("tieu_de") or fallback or doc_id

    def source_kind(self, doc_id: str) -> str:
        """'pdf' nếu nguồn là file (PDF/DOCX/ảnh), 'web' nếu là trang web."""
        f = (self.meta.get(doc_id) or {}).get("file") or ""
        return "pdf" if Path(f).suffix.lower() in FILE_EXT else "web"

    def doc_type_label(self, doc_id: str) -> str:
        f = (self.meta.get(doc_id) or {}).get("file") or ""
        return FILE_EXT.get(Path(f).suffix.lower(), "Web")

    def citation_source(self, doc_id: str) -> dict:
        m = self.meta.get(doc_id) or {}
        kind = self.source_kind(doc_id)
        url = public_url(m, self.public_hosts)
        return {"title": self.title(doc_id), "type": kind, "file": m.get("file") if kind == "pdf" else None, "url": url}

    def is_indexed(self, doc_id: str) -> bool:
        if self.indexed_docs is not None:
            return doc_id in self.indexed_docs
        return bool(self.chunks_by_doc.get(doc_id))

    def doc_row(self, doc_id: str) -> dict:
        m = self.meta[doc_id]
        cs = self.chunks_by_doc.get(doc_id, [])
        indexed = self.is_indexed(doc_id)
        return {"doc_id": doc_id, "title": self.title(doc_id), "file": m.get("file") or "", "category": m.get("doc_type") or "khac", "type": self.doc_type_label(doc_id),
                "chunks": len(cs), "version": int(m.get("version") or 1), "status": "indexed" if (indexed and cs) else "error",
                "updated_at": str(m.get("issued_date") or m.get("posted_date") or self.frozen_date or "")}

    def listed_docs(self) -> list[str]:
        """Tài liệu hiển thị cho quản trị: in_scope = true."""
        return [d for d, m in self.meta.items() if m.get("in_scope")]

    def doc_detail(self, doc_id: str) -> dict | None:
        if doc_id not in self.meta or not self.meta[doc_id].get("in_scope"):
            return None
        m, cs = self.meta[doc_id], self.chunks_by_doc.get(doc_id, [])
        d = self.doc_row(doc_id)
        d.update({"pages": max([c["page_end"] for c in cs], default=1), "indexed_at": self.frozen_date, "effective_date": str(m.get("issued_date") or "") or None,
                  "url": public_url(m, self.public_hosts)})
        return d

    def chunks(self, doc_id: str, type_: str = "all", q: str = "", page: int | None = None, cursor: int = 0, limit: int = 10) -> dict:
        cs = self.chunks_by_doc.get(doc_id, [])
        if type_ == "table":
            cs = [c for c in cs if c["is_table"]]
        elif type_ == "text":
            cs = [c for c in cs if not c["is_table"]]
        if page is not None:
            cs = [c for c in cs if c["page"] <= page <= c["page_end"]]
        if q:
            ql = q.casefold()
            cs = [c for c in cs if ql in c["text"].casefold() or ql in c["loc"].casefold()]
        total = len(cs)
        part = cs[cursor:cursor + limit]
        nxt = str(cursor + limit) if cursor + limit < total else None
        items = [{k: c[k] for k in ("chunk_id", "doc_id", "page", "loc", "tokens", "is_table", "text")} for c in part]
        return {"items": items, "total": total, "next_cursor": nxt} if nxt else {"items": items, "total": total}

    # ------------------------------------------------------------------ phục vụ file gốc
    def resolve_file(self, doc_id: str) -> tuple:
        """('redirect', url) | ('file', Path, mime) | ('none',).
        Chặn file gốc khi tài liệu in_scope=false hoặc có vùng excluded_pii (danh sách cá nhân): chỉ chuyển tới URL công khai nếu có.
        Chỉ phục vụ file nằm TRONG raw_dir (chống path traversal)."""
        m = self.meta.get(doc_id)
        if not m:
            return ("none",)
        pub = public_url(m, self.public_hosts)
        if (not m.get("in_scope")) or doc_id in self.pii_docs:
            return ("redirect", pub) if pub else ("none",)
        if m.get("status") not in ("hieu_luc", "het_hieu_luc") or not self.is_indexed(doc_id) or not self.chunks_by_doc.get(doc_id):
            return ("none",)
        if self.source_kind(doc_id) == "web":
            return ("redirect", pub) if pub else ("none",)
        base = self.raw_dir.resolve()
        try:
            p = (base / (m.get("file") or "")).resolve()
            p.relative_to(base)
        except (ValueError, OSError):
            return ("none",)
        if not p.is_file():
            return ("redirect", pub) if pub else ("none",)
        return ("file", p, mimetypes.guess_type(p.name)[0] or "application/octet-stream")
