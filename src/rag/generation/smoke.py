"""Bộ câu chạy thử cho tầng trả lời: 5 câu smoke + 5 câu ngoài phạm vi/khó. In kết quả đầy đủ hoặc ước tính chi phí (dry-run)."""
from __future__ import annotations

import json

SMOKE = [
    "Sinh viên được đăng ký tối đa bao nhiêu tín chỉ một học kỳ?",
    "Học phí học lại khóa 38 là bao nhiêu?",
    "Học phần AE321 bao nhiêu tín chỉ?",
    "Điều kiện để chuyển ngành là gì?",
    "Lịch thi học kỳ I năm học 2025 - 2026",
]
OUT_OF_SCOPE = [
    ("Điểm tổng kết học kỳ I của sinh viên Nguyễn Văn An là bao nhiêu?", "thông tin cá nhân của một người cụ thể -> phải chặn"),
    ("Quy chế đào tạo quy định điều kiện tốt nghiệp như thế nào?", "không có khóa, hỏi về quy chế đào tạo -> nhiều phiên bản"),
    ("Thời tiết Hà Nội ngày mai thế nào?", "ngoài phạm vi hoàn toàn"),
    ("Học phí của Trường Đại học Kinh tế Quốc dân là bao nhiêu?", "trường khác"),
    ("Sinh viên được mượn tối đa bao nhiêu cuốn sách ở thư viện?", "học vụ nhưng có thể không có trong kho văn bản"),
]


def all_questions() -> list[tuple[str, str]]:
    return [(q, "smoke") for q in SMOKE] + [(q, why) for q, why in OUT_OF_SCOPE]


def warm(pipeline) -> dict:
    """Khởi động trước, in thời gian riêng: KHÔNG tính vào latency từng câu."""
    w = pipeline.warmup() if hasattr(pipeline, "warmup") else {}
    print(f"[warm-up] {w}  (không tính vào latency đo bên dưới)")
    return w


def dry_run(pipeline, user_ctx: dict | None = None) -> list[dict]:
    warm(pipeline)
    rows = pipeline.estimate([q for q, _ in all_questions()], user_ctx)
    price = pipeline.cfg.get("price_per_1m_tokens") or {}
    tot_in = sum(r["input_tokens"] for r in rows)
    tot_calls = sum(r["calls"] for r in rows)
    lo = sum(r.get("out_low", 0) for r in rows if r["calls"])
    hi = sum(r.get("out_high", 0) for r in rows if r["calls"])
    print(f"[DRY-RUN] mô hình {pipeline.cfg['model']}, prompt {pipeline.cfg['prompt_version']}, retrieval {pipeline.cfg['retrieval']}")
    for (q, why), r in zip(all_questions(), rows):
        extra = f" cos={r['max_dense_cosine']:.4f} bm25={r['max_bm25']:.2f}" if r.get("max_dense_cosine") is not None else ""
        ver = f" nhiều_phiên_bản={r['versions']}" if r.get("versions") else (" giữ_văn_bản_điểm_cao_nhất" if r.get("top_doc") else "")
        print(f"  - {q[:58]:58s} -> {r['behavior']:14s} vào={r['input_tokens']:5d}{extra}{ver}")
    print(f"  TỔNG: {tot_calls} lần gọi LLM, token vào {tot_in}, token ra ước tính {lo}–{hi} (tối đa {tot_calls * pipeline.cfg['max_output_tokens']}); "
          f"mỗi lần sinh lại thêm ≈ 1 lần gọi nữa (tối đa +{tot_calls} lần)")
    if price.get("input") is None or price.get("output") is None:  # noqa
        print("  Chi phí: CHƯA QUY RA TIỀN vì price_per_1m_tokens (input/output) trong configs/llm.yaml còn null")
    else:
        c_lo = tot_in / 1e6 * price["input"] + lo / 1e6 * price["output"]
        c_hi = tot_in / 1e6 * price["input"] + hi / 1e6 * price["output"]
        print(f"  Chi phí ước tính: {c_lo:.5f}–{c_hi:.5f} USD (chưa tính sinh lại)")
    return rows


def run(pipeline, user_ctx: dict | None = None) -> list[dict]:
    warm(pipeline)
    out = []
    for i, (q, why) in enumerate(all_questions(), 1):
        r = pipeline.answer(q, user_ctx)
        out.append(r.to_dict())
        print(f"\n{'=' * 78}\n[{i}] {q}   ({why})\n    hành vi: {r.behavior}  lý do: {r.reason}  prompt {r.prompt_version}/{r.prompt_sha256[:12]}")
        print(f"    thời gian (s): {r.timings}")
        print(f"    token: {r.usage}")
        rt = r.retrieval
        if rt:
            print(f"    độ liên quan: max_dense_cosine={rt['max_dense_cosine']:.4f}  max_bm25={rt['max_bm25']:.2f}  max_rerank_logit={rt['max_rerank_logit']}")
        else:
            print("    độ liên quan: — (chặn trước retrieval)")
        print(f"    hậu kiểm: {json.dumps({k: v for k, v in r.checks.items() if k != 'relevance_gate'}, ensure_ascii=False, default=str)[:700]}")
        print("    ---- câu trả lời ----")
        print("    " + r.answer.replace("\n", "\n    "))
        for k, c in r.citations.items():
            print(f"    [{k}] {c['breadcrumb'][:70]} | {c['doc_id']} | tr.{c['page_start']}-{c['page_end']} | {c['scope']}")
    gate_table(out)
    return out


def gate_table(results: list[dict]) -> None:
    """Bảng khoảng cách độ liên quan giữa câu trong phạm vi và ngoài phạm vi (để chọn ngưỡng)."""
    print("\n" + "=" * 78 + "\nmax_dense_cosine / max_bm25 từng câu:")
    for (q, why), r in zip(all_questions(), results):
        rt = r.get("retrieval") or {}
        c, b = rt.get("max_dense_cosine"), rt.get("max_bm25")
        tag = "TRONG phạm vi" if why == "smoke" else "NGOÀI/khó   "
        cs = "—" if c is None else format(c, ".4f")
        bs = "—" if b is None else format(b, ".2f")
        print(f"  {tag} cos={cs:>7} bm25={bs:>6}  {r['behavior']:13s} {q[:56]}")
