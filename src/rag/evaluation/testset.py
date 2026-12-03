"""Lõi bộ câu hỏi đánh giá: schema, đọc/ghi questions.jsonl, định vị quote trong văn bản tài liệu, độ trùng từ, chia dev/test.

Văn bản tài liệu = data/processed/docs/<doc_id>.txt (văn bản đã nối trang; đây là gốc tọa độ char_start/char_end của chunk).
Không gọi mạng. Mọi hàm ở đây kiểm thử được độc lập (tests/test_testset_core.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import random
from collections import Counter
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from rag.config import ROOT, load_config

DOCS_DIR = ROOT / "data" / "processed" / "docs"
TYPES = ("factoid", "dieu_kien", "thu_tuc", "tra_bang", "nhieu_doan", "khau_ngu")
BEHAVIORS = ("answer", "refuse", "ask_clarify_or_multi_version")
STATUSES = ("pending", "accepted", "edited", "rejected", "unsure")   # unsure = "Không chắc" (chưa tính vào bộ chấm)
SCORED = ("accepted", "edited")
OOS_KINDS = ("khong_lien_quan", "cung_linh_vuc", "ca_nhan", "de_nham")


def testset_config() -> dict:
    cfg = load_config("testset")
    cfg["paths"] = {k: ROOT / v for k, v in cfg["paths"].items()}
    return cfg


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ văn bản tài liệu
_doc_cache: dict[tuple[str, str], str] = {}


def load_doc_text(doc_id: str, docs_dir: Path | None = None) -> str:
    """Đọc đúng văn bản gốc tọa độ (không chuẩn hóa, giữ nguyên ký tự để char_start/char_end khớp chunk)."""
    d = Path(docs_dir or DOCS_DIR)
    key = (str(d), doc_id)
    if key not in _doc_cache:
        _doc_cache[key] = (d / f"{doc_id}.txt").read_text(encoding="utf-8")
    return _doc_cache[key]


def doc_sha(doc_id: str, docs_dir: Path | None = None) -> str:
    return sha256_text(load_doc_text(doc_id, docs_dir))


def clear_doc_cache() -> None:
    _doc_cache.clear()


# ------------------------------------------------------------------ chuẩn hóa + định vị quote
def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _norm_with_map(text: str) -> tuple[str, list[int]]:
    """NFC + gộp mọi chuỗi khoảng trắng thành 1 dấu cách. Trả (chuỗi chuẩn hóa, map: vị trí chuẩn hóa -> vị trí trong text gốc).

    Văn bản tài liệu đã ở dạng NFC (kiểm bằng test) nên NFC từng ký tự không đổi độ dài; nếu gặp ký tự đổi độ dài thì
    vẫn lập map theo ký tự gốc đầu tiên của cụm."""
    out: list[str] = []
    mp: list[int] = []
    prev_space = True  # bỏ khoảng trắng đầu
    for i, ch in enumerate(text):
        if ch.isspace():
            if not prev_space:
                out.append(" ")
                mp.append(i)
                prev_space = True
            continue
        n = unicodedata.normalize("NFC", ch)
        for c in n:
            out.append(c)
            mp.append(i)
        prev_space = False
    if out and out[-1] == " ":
        out.pop()
        mp.pop()
    return "".join(out), mp


def norm_text(s: str) -> str:
    return _norm_with_map(s)[0]


def locate_quote(text: str, quote: str, window: tuple[int, int] | None = None, fuzzy_min: float = 0.9) -> dict:
    """Tìm `quote` trong `text` (văn bản tài liệu).

    Trả {"method": "exact"|"fuzzy"|"none", "char_start", "char_end", "score"}; char_* là tọa độ trong `text` GỐC.
    Khớp chính xác sau chuẩn hóa NFC + khoảng trắng; có nhiều chỗ khớp thì ưu tiên chỗ nằm trong `window` (đơn vị sinh), rồi chỗ đầu tiên.
    Không khớp: khớp mờ (rapidfuzz partial alignment) với điểm >= fuzzy_min. Không được: method "none".
    """
    q = norm_text(quote)
    none = {"method": "none", "char_start": None, "char_end": None, "score": 0.0}
    if not q:
        return none
    tn, mp = _norm_with_map(text)
    hits: list[int] = []
    i = tn.find(q)
    while i != -1 and len(hits) < 200:
        hits.append(i)
        i = tn.find(q, i + 1)

    def to_span(a: int, b: int) -> tuple[int, int]:
        s = mp[a]
        e = mp[b - 1] + 1  # b là cận trên (không gồm) trong chuỗi chuẩn hóa
        return s, e

    if hits:
        pick = hits[0]
        if window is not None:
            inside = [h for h in hits if window[0] <= mp[h] and mp[h + len(q) - 1] < window[1]]
            if inside:
                pick = inside[0]
        s, e = to_span(pick, pick + len(q))
        return {"method": "exact", "char_start": s, "char_end": e, "score": 1.0}
    try:
        from rapidfuzz import fuzz
    except ImportError:  # pragma: no cover
        return none
    best = None
    if window is not None:  # ưu tiên tìm trong đơn vị sinh (nhanh và đúng chỗ)
        lo = max(0, bisect_left_map(mp, window[0]))
        hi = bisect_left_map(mp, window[1] + 1)
        sub = tn[lo:hi]
        if len(sub) >= len(q) * 0.5:
            al = fuzz.partial_ratio_alignment(q, sub)
            if al is not None:
                best = (al.score / 100.0, lo + al.dest_start, lo + al.dest_end)
    if best is None or best[0] < fuzzy_min:
        al = fuzz.partial_ratio_alignment(q, tn)
        if al is not None and (best is None or al.score / 100.0 > best[0]):
            best = (al.score / 100.0, al.dest_start, al.dest_end)
    # khớp mờ KHÔNG được làm đổi số (24 ≠ 25): đáp án là con số thì quote sai số = quote bịa
    if best and best[0] >= fuzzy_min and best[2] > best[1] and re.findall(r"\d+", q) == re.findall(r"\d+", tn[best[1]:best[2]]):
        s, e = to_span(best[1], best[2])
        return {"method": "fuzzy", "char_start": s, "char_end": e, "score": round(best[0], 4)}
    return none


def bisect_left_map(mp: list[int], pos: int) -> int:
    import bisect
    return bisect.bisect_left(mp, pos)


# ------------------------------------------------------------------ độ trùng từ
_STOP: frozenset[str] | None = None
_PUNCT = re.compile(r"[^\w\s]|_", re.U)


def _stopwords() -> frozenset[str]:
    global _STOP
    if _STOP is None:
        p = ROOT / "configs" / "stopwords_vi.txt"
        words: set[str] = set()
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip().lower()
                if line and not line.startswith("#"):
                    words.add(line)
        _STOP = frozenset(words)
    return _STOP


def word_tokens(text: str) -> list[str]:
    """Tách từ tiếng Việt bằng pyvi (từ ghép nối bằng '_'); không có pyvi thì tách theo khoảng trắng. Chữ thường, bỏ dấu câu."""
    t = nfc(text).lower()
    try:
        from pyvi import ViTokenizer
        t = ViTokenizer.tokenize(t)
    except Exception:  # noqa: BLE001
        pass
    out = []
    for w in t.split():
        w = re.sub(r"^[^\w]+|[^\w]+$", "", w).strip("_")
        if w:
            out.append(w)
    return out


def lexical_overlap(question: str, span_texts: list[str], drop_stop: bool = True) -> float:
    """Tỉ lệ token (sau tách từ pyvi) của câu hỏi có trong các span. drop_stop=True bỏ từ dừng (đo từ nội dung)."""
    qt = word_tokens(question)
    if drop_stop:
        sw = _stopwords()
        qt = [t for t in qt if t not in sw and t.replace("_", " ") not in sw]
    if not qt:
        return 0.0
    st: set[str] = set()
    for s in span_texts:
        toks = word_tokens(s)
        st.update(toks)
        for t in toks:  # từ ghép cũng khớp theo từng âm tiết (câu hỏi hay tách cụm khác văn bản)
            if "_" in t:
                st.update(t.split("_"))
    hit = 0
    for t in qt:
        if t in st or (("_" in t) and all(p in st for p in t.split("_"))):
            hit += 1
    return round(hit / len(qt), 4)


def _plain_words(s: str) -> list[str]:
    return [w for w in re.sub(r"[^\w\s]", " ", nfc(s).lower()).split() if w]


def max_copied_run(question: str, span_texts: list[str]) -> int:
    """Độ dài (số từ) của cụm từ liên tiếp DÀI NHẤT mà câu hỏi chép nguyên từ span."""
    q = _plain_words(question)
    best = 0
    for s in span_texts:
        w = _plain_words(s)
        if not q or not w:
            continue
        prev = [0] * (len(w) + 1)
        for i in range(1, len(q) + 1):
            cur = [0] * (len(w) + 1)
            qi = q[i - 1]
            for j in range(1, len(w) + 1):
                if qi == w[j - 1]:
                    cur[j] = prev[j - 1] + 1
                    if cur[j] > best:
                        best = cur[j]
            prev = cur
    return best


def is_duplicate(q: str, others: list[str], ratio: int = 90) -> str | None:
    """Câu trùng (rapidfuzz token_sort_ratio >= ratio) với một câu trong others thì trả câu đó."""
    from rapidfuzz import fuzz
    a = " ".join(_plain_words(q))
    for o in others:
        if fuzz.token_sort_ratio(a, " ".join(_plain_words(o))) >= ratio:
            return o
    return None


# ------------------------------------------------------------------ phủ span
def span_coverage(chunk: tuple[int, int], span: tuple[int, int]) -> float:
    """Ký tự giao nhau / độ dài span (cùng doc_id do người gọi kiểm)."""
    (cs, ce), (ss, se) = chunk, span
    if se <= ss or cs is None or ce is None:
        return 0.0
    inter = max(0, min(ce, se) - max(cs, ss))
    return inter / (se - ss)


def union_coverage(intervals: list[tuple[int, int]], span: tuple[int, int]) -> float:
    """Phần span được phủ bởi HỢP các đoạn (cùng doc)."""
    ss, se = span
    if se <= ss:
        return 0.0
    cl = sorted((max(a, ss), min(b, se)) for a, b in intervals if a is not None and b is not None and min(b, se) > max(a, ss))
    tot, cur_s, cur_e = 0, None, None
    for a, b in cl:
        if cur_e is None or a > cur_e:
            if cur_e is not None:
                tot += cur_e - cur_s
            cur_s, cur_e = a, b
        else:
            cur_e = max(cur_e, b)
    if cur_e is not None:
        tot += cur_e - cur_s
    return tot / (se - ss)


# ------------------------------------------------------------------ đọc/ghi questions.jsonl
def load_questions(path: Path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def save_questions(rows: list[dict], path: Path, keep_bak: int = 30) -> None:
    """Ghi atomic (file tạm rồi os.replace) sau khi sao lưu bản cũ thành .bak có timestamp (giữ `keep_bak` bản mới nhất)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and p.stat().st_size > 0:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        (p.parent / f"{p.name}.{stamp}.bak").write_bytes(p.read_bytes())
        baks = sorted(p.parent.glob(p.name + ".*.bak"))
        for old in baks[:-keep_bak]:
            old.unlink(missing_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, p)


def append_log(path: Path, rec: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def new_question(**kw) -> dict:
    """Bản ghi câu hỏi theo schema (mục 4); trường không truyền lấy mặc định."""
    q = {"id": "", "question": "", "user_ctx": {}, "in_scope": True, "expected_behavior": "answer", "type": "factoid", "doc_type": "",
         "expected": [], "answer_ref": "", "version_note": "", "lexical_overlap": None, "split": "", "created_by": "llm",
         "gen": {"model": "", "prompt_sha256": "", "unit": ""},
         "review": {"status": "pending", "reviewer": "", "time": "", "note": ""}}
    q.update(kw)
    return q


def next_id(rows: list[dict], prefix: str = "q") -> str:
    n = 0
    for r in rows:
        m = re.fullmatch(rf"{re.escape(prefix)}(\d+)", r.get("id", ""))
        if m:
            n = max(n, int(m.group(1)))
    return f"{prefix}{n + 1:04d}"


def span_texts(q: dict, docs_dir: Path | None = None) -> list[str]:
    out = []
    for e in q.get("expected") or []:
        try:
            out.append(load_doc_text(e["doc_id"], docs_dir)[e["char_start"]:e["char_end"]])
        except (OSError, KeyError, TypeError):
            out.append(e.get("quote", ""))
    return out


def recompute_overlap(q: dict, docs_dir: Path | None = None) -> float | None:
    if not q.get("expected"):
        return None
    return lexical_overlap(q["question"], span_texts(q, docs_dir))


def fix_span(e: dict, docs_dir: Path | None = None) -> dict:
    """Gán lại quote = đúng đoạn văn bản tại [char_start, char_end) (bỏ khoảng trắng đầu/cuối, cập nhật tọa độ tương ứng)."""
    t = load_doc_text(e["doc_id"], docs_dir)
    s, en = int(e["char_start"]), int(e["char_end"])
    s, en = max(0, min(s, len(t))), max(0, min(en, len(t)))
    while s < en and t[s].isspace():
        s += 1
    while en > s and t[en - 1].isspace():
        en -= 1
    return {**e, "char_start": s, "char_end": en, "quote": t[s:en], "doc_sha256": sha256_text(t)[:16]}


# ------------------------------------------------------------------ chia dev/test
def _is_human(r: dict) -> bool:
    return r.get("created_by") == "human" or r.get("source") == "human"


def assign_splits(rows: list[dict], seed: int = 42, dev_frac: float = 0.3, statuses=SCORED, split_cfg: dict | None = None) -> dict[str, int]:
    """Gán split cho các câu accepted/edited CHƯA có split. Câu đã có split được GIỮ NGUYÊN (đã chạy tham số trên dev thì không đổi tập).

    split_cfg=None: kiểu cũ - phân tầng (type, doc_type), dev_frac chung.
    split_cfg (configs/testset.yaml: split):
      dev_frac: {answer: 0.3, refuse: 0.5, ask_clarify_or_multi_version: 0.5}   # theo expected_behavior
      human: test            # câu người viết: toàn bộ vào test (không dùng để chỉnh tham số)
      group_by: doc          # cùng doc_id (câu cùng tài liệu = cùng đợt) thì cùng split
      group_exempt: {ask_clarify_or_multi_version: {dev_count: 1}}   # ngoại lệ: không gom theo doc_id; ít nhất 1 câu vào dev (nếu có >= 2 câu), còn lại test
      pinned_dev: [q0092, q0150]   # câu sửa nhãn sau khi xem đầu ra hệ thống trên dev: luôn ở dev (tránh rò rỉ sang test)
    Phân tầng theo expected_behavior x doc_type. Nhóm (cùng doc_id chính = doc của span đầu) được gán NGUYÊN khối: duyệt nhóm lớn trước,
    mỗi nhóm vào bên làm sai số so với mục tiêu từng tầng nhỏ hơn; hòa thì theo seed. Câu refuse không có tài liệu: mỗi câu một nhóm.
    Trả {split: số câu mới gán}."""
    if split_cfg is None:
        return _assign_splits_by_type(rows, seed, dev_frac, statuses)
    fr = {k: float(v) for k, v in (split_cfg.get("dev_frac") or {}).items()}
    default = float(split_cfg.get("dev_frac_default", dev_frac))
    added = {"dev": 0, "test": 0}
    # câu GHIM vào dev (nhãn sửa/kiểm sau khi đã thấy đầu ra hệ thống trên dev): luôn ở dev, kể cả khi trước đó nằm ở test
    pinned = set(split_cfg.get("pinned_dev") or [])
    for r in rows:
        if r["id"] in pinned and r["review"]["status"] in statuses and r.get("split") != "dev":
            r["split"] = "dev"
            added["dev"] += 1
    todo = []
    for r in rows:
        if r["review"]["status"] not in statuses or r.get("split"):
            continue
        if _is_human(r) and split_cfg.get("human", "test") == "test":
            r["split"] = "test"
            added["test"] += 1
        else:
            todo.append(r)
    scored = [r for r in rows if r["review"]["status"] in statuses and not _is_human(r)]
    # ngoại lệ không gom theo doc_id (vd ask_clarify): mỗi câu tự xét; đúng `dev_count` câu vào dev nếu có >= 2 câu, còn lại vào test
    exempt = split_cfg.get("group_exempt") or {}
    for beh, ex in exempt.items():
        pool = [r for r in scored if r["expected_behavior"] == beh]
        want = int((ex or {}).get("dev_count", 1)) if len(pool) >= 2 else 0
        have = sum(1 for r in pool if r.get("split") == "dev")
        new = sorted((r for r in pool if not r.get("split")), key=lambda r: r["id"])
        random.Random(f"{seed}|exempt|{beh}").shuffle(new)
        for i, r in enumerate(new):
            r["split"] = "dev" if i < max(0, want - have) else "test"
            added[r["split"]] += 1
    todo = [r for r in todo if r["expected_behavior"] not in exempt]
    scored = [r for r in scored if r["expected_behavior"] not in exempt]
    stratum = lambda r: (r["expected_behavior"], r.get("doc_type") or "")  # noqa: E731
    n_s = Counter(stratum(r) for r in scored)
    cur = {st: {"dev": 0, "test": 0} for st in n_s}
    for r in scored:
        if r.get("split") in ("dev", "test"):
            cur[stratum(r)][r["split"]] += 1
    by_group: dict[str, list[dict]] = {}
    for r in todo:
        d = r["expected"][0]["doc_id"] if r.get("expected") else r["id"]
        by_group.setdefault(d if split_cfg.get("group_by", "doc") == "doc" else r["id"], []).append(r)
    # nhóm đã có thành viên được gán (từ lần trước) thì theo split đó
    fixed = {}
    for r in scored:
        if r.get("split") in ("dev", "test"):
            d = r["expected"][0]["doc_id"] if r.get("expected") else r["id"]
            fixed.setdefault(d, r["split"])
    rng = random.Random(f"{seed}|split")
    keys = sorted(by_group)
    rng.shuffle(keys)
    keys.sort(key=lambda k: -len(by_group[k]))   # ổn định: nhóm lớn trước, hòa theo thứ tự xáo trộn theo seed
    for k in keys:
        grp = by_group[k]
        if k in fixed:
            side = fixed[k]
        else:
            cnt = Counter(stratum(r) for r in grp)
            err = {}
            for side in ("dev", "test"):
                e = 0.0
                for st, c in cnt.items():
                    f = fr.get(st[0], default)
                    tgt = (f if side == "dev" else 1 - f) * n_s[st]
                    e += (cur[st][side] + c - tgt) ** 2 - (cur[st][side] - tgt) ** 2
                err[side] = e
            side = "dev" if err["dev"] < err["test"] else "test" if err["test"] < err["dev"] else rng.choice(["dev", "test"])
        for r in grp:
            r["split"] = side
            cur[stratum(r)][side] += 1
            added[side] += 1
    return added


def _assign_splits_by_type(rows: list[dict], seed: int, dev_frac: float, statuses) -> dict[str, int]:
    strata: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        if r["review"]["status"] in statuses:
            strata.setdefault((r["type"], r["doc_type"]), []).append(r)
    added = {"dev": 0, "test": 0}
    carry = 0.0
    for key in sorted(strata):
        grp = sorted(strata[key], key=lambda r: r["id"])
        have_dev = sum(1 for r in grp if r.get("split") == "dev")
        new = [r for r in grp if not r.get("split")]
        if not new:
            continue
        want_total = dev_frac * len(grp) + carry
        want_dev = max(0, int(round(want_total)))
        carry = want_total - want_dev
        n_dev = max(0, min(len(new), want_dev - have_dev))
        rng = random.Random(f"{seed}|{key[0]}|{key[1]}")
        order = list(new)
        rng.shuffle(order)
        for i, r in enumerate(order):
            r["split"] = "dev" if i < n_dev else "test"
            added[r["split"]] += 1
    return added


# ------------------------------------------------------------------ bộ riêng test2: chia dev2/test2
TEST2_SPLITS = ("dev2", "test2")
TEST2_FP_EXTRA = ("nhom", "source_tag", "history")   # đầu vào/nhãn báo cáo của test2, cũng nằm trong sha


def source_tag(r: dict) -> str:
    """Nhãn người viết câu, lấy từ đầu ghi_chu ([Người viết] / [AI viết])."""
    m = re.match(r"\s*\[(Người viết|AI viết)\]", nfc(r.get("ghi_chu") or ""))
    if not m:
        raise ValueError(f"{r.get('id')}: ghi_chu không bắt đầu bằng [Người viết] hoặc [AI viết]")
    return m.group(1)


def assign_test2_split(rows: list[dict], cfg: dict, statuses=SCORED) -> dict[str, int]:
    """Chia câu accepted/edited của bộ test2: đúng cfg["dev_n"] câu vào dev2, còn lại test2 (sửa tại chỗ split + source_tag).

    Phân tầng nhom x expected_behavior bằng phần dư lớn nhất; mỗi nhom có >= min_dev_per_nhom câu ở dev2 và đa số ở test2.
    Mỗi bản ghi (kể cả câu tiep_noi kèm history) là một đơn vị. Hòa thì theo seed. Đã chia rồi thì dừng (không chia lại)."""
    if any(r.get("split") == "dev2" for r in rows):
        raise ValueError("test2 đã được chia (đã có câu split=dev2): không chia lại")
    live = sorted((r for r in rows if r["review"]["status"] in statuses), key=lambda r: r["id"])
    dev_n, seed, low = int(cfg["dev_n"]), cfg.get("seed", 42), int(cfg.get("min_dev_per_nhom", 1))
    cells: dict[tuple[str, str], list[dict]] = {}
    for r in live:
        cells.setdefault((r["nhom"], r["expected_behavior"]), []).append(r)
    size = Counter(r["nhom"] for r in live)
    cap = {g: (n - 1) // 2 for g, n in size.items()}   # đa số ở test2
    if any(c < low for c in cap.values()) or not sum(min(low, c) for c in cap.values()) <= dev_n <= sum(cap.values()):
        raise ValueError(f"không chia được dev_n={dev_n} với các nhóm {dict(size)}")
    rng = random.Random(f"{seed}|test2|tie")
    keys = sorted(cells)
    tie = {k: rng.random() for k in keys}
    quota = {k: len(cells[k]) * dev_n / len(live) for k in keys}
    alloc = {k: int(quota[k] + 1e-9) for k in keys}
    got = lambda g: sum(n for (gg, _), n in alloc.items() if gg == g)  # noqa: E731
    rank = lambda k: (-round(quota[k] - alloc[k], 9), tie[k])  # noqa: E731  (phần dư lớn trước)
    for g in sorted(size):
        while got(g) < low:
            alloc[min((k for k in keys if k[0] == g and alloc[k] < len(cells[k])), key=rank)] += 1
        while got(g) > cap[g]:
            alloc[max((k for k in keys if k[0] == g and alloc[k] > 0), key=rank)] -= 1
    while sum(alloc.values()) < dev_n:
        alloc[min((k for k in keys if alloc[k] < len(cells[k]) and got(k[0]) < cap[k[0]]), key=rank)] += 1
    while sum(alloc.values()) > dev_n:
        alloc[max((k for k in keys if alloc[k] > 0 and got(k[0]) > low), key=rank)] -= 1
    for r in rows:
        r["source_tag"] = source_tag(r)
        r["split"] = ""
    for k in keys:
        order = list(cells[k])
        random.Random(f"{seed}|test2|{k[0]}|{k[1]}").shuffle(order)
        for i, r in enumerate(order):
            r["split"] = "dev2" if i < alloc[k] else "test2"
    return {s: sum(1 for r in live if r["split"] == s) for s in TEST2_SPLITS}


# ------------------------------------------------------------------ gộp kết quả của nhiều người duyệt
def merge_reviews(base: list[dict], others: list[list[dict]]) -> tuple[list[dict], dict]:
    """Gộp các bản questions.jsonl do nhiều người duyệt (mỗi người một hàng đợi riêng) vào `base`.

    Mỗi id: lấy bản đã duyệt (status != pending) có review.time MỚI NHẤT; chưa ai duyệt thì giữ bản của base. Câu mới (id chưa có trong base,
    thường là câu người viết thêm) được thêm vào. Trả (danh sách đã gộp theo thứ tự base rồi câu mới, thống kê)."""
    by_id = {q["id"]: q for q in base}
    order = [q["id"] for q in base]
    st = {"updated": 0, "added": 0, "conflicts": 0}
    for rows in others:
        for q in rows:
            cur = by_id.get(q["id"])
            if cur is None:
                by_id[q["id"]] = q
                order.append(q["id"])
                st["added"] += 1
                continue
            a, b = cur["review"], q["review"]
            if b["status"] == "pending":
                continue
            if a["status"] != "pending" and a.get("time") and b.get("time") and a["time"] != b["time"] and a.get("reviewer") != b.get("reviewer"):
                st["conflicts"] += 1
            if a["status"] == "pending" or (b.get("time") or "") > (a.get("time") or ""):
                by_id[q["id"]] = q
                st["updated"] += 1
    return [by_id[i] for i in order], st


def split_fingerprint(rows: list[dict], split: str, extra: tuple[str, ...] = ()) -> dict:
    """sha256 của tập câu một split (theo id + nội dung chấm) và đếm theo expected_behavior x doc_type. Chỉ câu accepted/edited.
    extra: trường đưa thêm vào sha (test2); mặc định rỗng nên sha của dev/test cũ không đổi."""
    qs = sorted((r for r in rows if r["review"]["status"] in SCORED and r.get("split") == split), key=lambda r: r["id"])
    canon = [{"id": r["id"], "question": r["question"], "user_ctx": r.get("user_ctx"), "expected_behavior": r["expected_behavior"], "type": r["type"],
              "doc_type": r["doc_type"], "answer_ref": r.get("answer_ref", ""), "expected_match": r.get("expected_match"),
              "expected": [[e["doc_id"], e["char_start"], e["char_end"]] for e in r.get("expected") or []], **{k: r.get(k) for k in extra}} for r in qs]
    sha = hashlib.sha256(json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    counts: dict[tuple, int] = {}
    for r in qs:
        k = (r["expected_behavior"], r["doc_type"])
        counts[k] = counts.get(k, 0) + 1
    return {"n": len(qs), "sha256": sha, "counts": counts, "ids": [r["id"] for r in qs]}
