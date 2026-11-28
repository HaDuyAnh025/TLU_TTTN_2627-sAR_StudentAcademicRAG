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


def dry_run(pipeline, user_ctx: dict | None = None) -> list[dict]:
    rows = pipeline.estimate([q for q, _ in all_questions()], user_ctx)
    price = pipeline.cfg.get("price_per_1m_tokens") or {}
    tot_in = sum(r["input_tokens"] for r in rows)
    tot_calls = sum(r["calls"] for r in rows)
    lo = sum(r.get("out_low", 0) for r in rows if r["calls"])
    hi = sum(r.get("out_high", 0) for r in rows if r["calls"])
    print(f"[DRY-RUN] mô hình {pipeline.cfg['model']}, prompt {pipeline.cfg['prompt_version']}, retrieval {pipeline.cfg['retrieval']}")
    for (q, why), r in zip(all_questions(), rows):
        extra = f" điểm_hybrid={r['hybrid_score']:.4f} ngữ_cảnh={r['n_context']}" if r.get("hybrid_score") is not None else ""
        ver = f" nhiều_phiên_bản={r['versions']}" if r.get("versions") else ""
        print(f"  - {q[:62]:62s} -> {r['behavior']:34s} vào={r['input_tokens']:5d} token{extra}{ver}")
    print(f"  TỔNG: {tot_calls} lần gọi LLM, token vào {tot_in}, token ra ước tính {lo}–{hi} (tối đa {tot_calls * pipeline.cfg['max_output_tokens']}); "
          f"mỗi lần sinh lại thêm ≈ 1 lần gọi nữa (tối đa +{tot_calls} lần)")
    if price.get("input") is None or price.get("output") is None:
        print("  Chi phí: CHƯA QUY RA TIỀN vì price_per_1m_tokens (input/output) trong configs/llm.yaml còn null")
    else:
        c_lo = tot_in / 1e6 * price["input"] + lo / 1e6 * price["output"]
        c_hi = tot_in / 1e6 * price["input"] + hi / 1e6 * price["output"]
        print(f"  Chi phí ước tính: {c_lo:.5f}–{c_hi:.5f} USD (chưa tính sinh lại)")
    return rows


def run(pipeline, user_ctx: dict | None = None) -> list[dict]:
    out = []
    for i, (q, why) in enumerate(all_questions(), 1):
        r = pipeline.answer(q, user_ctx)
        out.append(r.to_dict())
        print(f"\n{'=' * 78}\n[{i}] {q}   ({why})\n    hành vi: {r.behavior}  lý do: {r.reason}  prompt {r.prompt_version}/{r.prompt_sha256[:12]}")
        print(f"    thời gian (s): {r.timings}")
        print(f"    token: {r.usage}")
        print(f"    hậu kiểm: {json.dumps(r.checks, ensure_ascii=False, default=str)[:600]}")
        print("    ---- câu trả lời ----")
        print("    " + r.answer.replace("\n", "\n    "))
        for k, c in r.citations.items():
            print(f"    [{k}] {c['breadcrumb'][:70]} | {c['doc_id']} | tr.{c['page_start']}-{c['page_end']} | {c['scope']}")
    return out
