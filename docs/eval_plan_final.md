# Kế hoạch đánh giá cuối (khai báo trước khi chạy test)

> Chốt ngày 2026-11-29, commit TRƯỚC khi chạy `python scripts/eval_retrieval.py --split test --final` và đánh giá e2e trên test. Số câu test và sha256 tập test ghi ở `data/eval/TESTSET_FROZEN.md` (chép sang `docs/frozen/`) sau khi duyệt xong câu human.

Tài liệu này khai báo hệ thống chính, các ablation, chỉ số và cách chia nhóm TRƯỚC khi chạy tập test. Định nghĩa chỉ số truy hồi: `docs/eval_metrics.md`.

## 1. Hệ thống chính

| Thành phần | Chốt |
|---|---|
| Chunking / index | c2, theo `data/processed/chunks/FROZEN.md` = `docs/frozen/FROZEN_2026-11-29d.md` |
| Truy hồi | **c2 + hybrid** (dense + BM25, RRF), không rerank |
| Cổng từ chối | refuse nếu **max_dense_cosine < 0.4640 HOẶC max_bm25 < 18.04** (ngưỡng chốt trên DEV: run `20261129-130200`, c2 / hybrid, giữ >= 95% câu answer) |
| Quyết định đa phiên bản | `v5_json_quote`, so khớp trích dẫn **fuzzy** (rapidfuzz partial_ratio >= 90, mọi số trong trích dẫn phải có trong chunk) |
| Prompt trả lời | v4 |
| Boost thời gian | **Không dùng** (`time_boost.enabled: false`). Thử nghiệm B trên dev: Recall@budget 0.7604 -> 0.7512 và q0081 giảm từ 1.0 xuống 0, nên không giữ |
| Mô hình | trả lời: theo `configs/llm.yaml`; judge: gpt-5.4-mini, thang 0/1/2, prompt cố định |

Lý do chọn mặc định không rerank (đo trên DEV, run `20261129-130200`): Recall@budget không tăng (0.760 -> 0.751) và tốn thêm khoảng 4,3 giây mỗi câu.

## 2. Ablation sẽ báo trên test

Chỉ để báo cáo so sánh, không để chọn lại hệ thống chính.

1. **Cấu hình chunk × chế độ:** c1, c2, c3 × hybrid, và c1, c2, c3 × bm25.
2. **Rerank:** c2 + hybrid_rerank (ONNX int8, n_rerank 10, max_length 256).
3. **VLM:** c2_novlm so với c2 trên câu `doc_type = ctdt` (chấm theo token vì tọa độ không so được).
4. **Quyết định đa phiên bản:** `v4_text`, `v5_exact`, `v5_fuzzy`.
5. **Cổng từ chối, 2 phương án** (`eval_e2e.py --gate`): `or` (hệ thống chính: dense < 0.4640 HOẶC bm25 < 18.04) và `dense` (chỉ dense < 0.4640, bỏ ngưỡng bm25). Cả hai dùng ngưỡng đã chốt trên dev.

## 3. Chỉ số

**Truy hồi** (định nghĩa trong `docs/eval_metrics.md`): Recall@1/3/5/10, MRR, Recall@budget (1500 token); span trúng khi HỢP chunk cùng `doc_id` phủ >= 50% ký tự span; `expected_match: "any"` thì trúng nếu bất kỳ span nào đạt, còn lại mọi span đều phải đạt. Độ trễ p50/p95 của retrieve và rerank tách riêng. Với câu có `user_ctx.khoa`: tỉ lệ chunk trong context có khóa khớp.

**Từ chối:** refuse_correct (câu refuse bị chặn đúng) và refuse_wrong (câu answer bị chặn nhầm) của từng cổng riêng và cổng kết hợp; AUC từng tín hiệu.

**End-to-end:**
- độ chính xác hành vi (answer / refuse / ask_clarify) và ma trận nhầm lẫn;
- number_recall, điểm judge (0/1/2), citation_hit, citation_coverage;
- latency, token, chi phí.

## 4. Cách chia nhóm

- **Tập test:** các câu `accepted/edited` có `split = test`, chia theo `configs/testset.yaml` mục `split` (answer 30% dev / 70% test; refuse 50/50; ask_clarify: đúng 1 câu vào dev, còn lại test; câu cùng `doc_id` cùng split; seed 42).
- **Nhóm LLM-sinh** (`created_by = llm`) và **nhóm human** (`source = human`, toàn bộ nằm trong test): mọi chỉ số báo riêng từng nhóm và gộp chung, kèm số câu mỗi nhóm.
- Ngoài ra chia theo `doc_type`, theo `type` câu hỏi, câu phụ thuộc khóa, và nhóm ctdt (ablation VLM).
- Nhóm human nhỏ nên báo kèm số câu, không suy diễn thống kê.
- **Quy mô đã chốt (2026-11-29):** dev 48 câu (34 answer, 3 ask_clarify, 11 refuse); test 120 câu (100 LLM-sinh, 20 human). sha256 và bảng chi tiết: `docs/frozen/DEV_FROZEN_2026-11-29.md`, `docs/frozen/TESTSET_FROZEN_2026-11-29.md`.
- **Chống rò rỉ:** câu đã được sửa nhãn sau khi xem đầu ra hệ thống thì luôn ở dev (`pinned_dev` trong `configs/testset.yaml`: q0092, q0150), xem `docs/eval_metrics.md` mục Chia dev/test.

## 5. Quy tắc

**Kết quả test chỉ dùng để báo cáo, không dùng để chọn hay chỉnh bất kỳ tham số nào.**

- Test chỉ chạy một lần cuối (`--split test --final`); không chạy lại sau khi thấy kết quả để điều chỉnh.
- Mọi ngưỡng, hệ số và lựa chọn trong mục 1 đã chốt trên dev trước khi chạy test.

## 6. Ablation sau test (Tuần 4) - khai báo TRƯỚC khi chạy

Phạm vi: c2, các chế độ `hybrid_linear` (alpha), `hybrid_mmr` (mmr_lambda), `hybrid_rerank` với 3 reranker (`bge_onnx`, `ms_marco_minilm`, `minilm_biencoder`; n_rerank 10, max_length 256), so với mốc `hybrid` (RRF, không rerank). Không đổi hệ thống chính ở mục 1 trừ khi đạt điều kiện dưới đây.

- **Quy tắc chọn tham số (chỉ trên DEV):** α (hybrid_linear) và λ (hybrid_mmr) là giá trị có R@budget cao nhất; hòa thì MRR cao hơn. Lưới: α ∈ {0.3, 0.5, 0.7}; λ ∈ {0.5, 0.7, 0.85}, mmr_pool 30, mmr_relevance "rrf".
- **Điều kiện thay hệ thống chính (chỉ xét trên DEV):** so với hybrid RRF cần đồng thời ΔR@budget >= +0.03, ΔMRR >= 0 và latency p50 <= 1 s. Kết quả TEST post-hoc không dùng cho quyết định này.
- **TEST post-hoc:** chạy một lần (cờ `--posthoc`, không tính vào TEST_RUN_LOCK) với α, λ đã chọn trên dev + 3 reranker + mốc hybrid; chỉ để báo cáo, ghi rõ "post-hoc, không dùng để chọn tham số". Độ trễ đo khi máy rảnh.
- **Chỉ số:** R@1/5/10, MRR, R@budget, Precision@1/3/5, n_docs_top5, latency p50/p95; bootstrap CI 95% (1000 lần, seed 42) cho R@budget và MRR; hiệu ghép cặp so với hybrid RRF.
- **Precision@k:** chunk trong top-k được tính là đúng khi cùng `doc_id` và giao >= 1 ký tự với một span vàng; Precision@k = số chunk đúng / k. `n_docs_top5` = số `doc_id` khác nhau trong top-5.
