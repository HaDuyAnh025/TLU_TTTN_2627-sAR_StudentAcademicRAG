# Kế hoạch đánh giá hệ thống v2 (khai báo trước khi chạy bất kỳ đánh giá nào)

> Cải tiến Tuần 6. **v1** (cấu hình đóng băng, `docs/eval_plan_final.md` mục 1) giữ nguyên làm mốc. Tài liệu này được commit trước khi chạy đánh giá v2 nào.
> Mọi tính năng mới là cờ trong `configs/v2.yaml`, mặc định **TẮT** cho tới khi chọn xong. Chunk, index, prompt trả lời v4, quyết định đa phiên bản v5_json_quote + fuzzy: không đổi.

## 1. Các tập câu

| Tập | Số câu | Vai trò | Khóa |
|---|---|---|---|
| dev | 48 | chọn | `data/eval/DEV_FROZEN.md` (đã có) |
| dev2 | 15 | chọn | `data/eval/TEST2_FROZEN.md`, sha256 `d11e58e97075531bf745d9bbf3669ca5662745d466b5e9cc7c9b5e12f266a464` |
| test2 | 25 (sha256 `db97d00073cff54bbaba4b8968c795b54d39f5d463d854ed8848d3ba3a5eb971`) | báo cáo cuối, chạy **một lần** | `data/eval/TEST2_FROZEN.md`; khóa riêng `data/eval/runs/TEST2_RUN_LOCK.json` |
| test (cũ) | 120 | chỉ kiểm không thoái lui, **post-hoc** | không dùng để chọn |

Không có `TEST2_FROZEN.md` thì chưa chạy chọn.

(Bổ sung sau commit đầu, trước mọi lần chạy đánh giá: `TEST2_FROZEN.md` được ghi 2026-12-03 17:08, cùng lúc kế hoạch được commit; bản lưu `docs/frozen/TEST2_FROZEN_2026-12-03.md`.)

## 1b. Rò rỉ đã biết (khai báo trước khi chạy)

- Trước khi viết kế hoạch và mã, khi xem định dạng file `data/eval/test2.jsonl`, người cài đặt đã nhìn thấy câu `t2_027` (nhóm `tiep_noi`, thuộc **dev2**) cùng số câu theo `nhom`.
- Câu `t2_027` (dev2) từng bị chép nguyên văn vào file test của bộ chấm ở commit `da8e194` (đã thay bằng câu bịa ở `136fdd9`).
- Câu này không được dùng làm ví dụ trong prompt, từ điển viết tắt hay test của v2. Từ điển viết tắt chỉ gồm đúng các mục được nêu trong đặc tả.
- 11 câu có số trong đáp án vàng không nằm trong span: `t2_003, t2_007, t2_010, t2_011, t2_014, t2_018, t2_023, t2_025, t2_027, t2_030, t2_032`. Giữ nguyên, áp như nhau cho v1 và v2.

## 2. Hệ thống và ứng viên

**A. Hội thoại nhiều lượt** - luôn có trong v2, không phải ứng viên. Có history (tối đa 3 câu hỏi trước của cùng hội thoại) thì gpt-4o-mini (temperature 0, max_tokens 120) viết lại câu hiện tại thành câu độc lập; khóa người dùng đã khai (`user_ctx`) được giữ. Không có history thì bỏ qua. Mốc v1 tắt A.

**B. Chuẩn hóa câu hỏi** (ứng viên)
- `B0`: không làm gì.
- `B1`: từ điển viết tắt `configs/abbrev.yaml` + khôi phục dấu bằng gpt-4o-mini (JSON `{cau_hoi_chuan}`, max_tokens 120). Mọi chuỗi số của câu đầu vào phải còn trong câu chuẩn và không có số mới; nếu không (hoặc JSON lỗi) thì dùng câu đầu vào.
- `B2`: B1 + multi-query: truy hồi bằng cả câu đầu vào và câu chuẩn, gộp RRF (4 danh sách).

Khi B1/B2 bật: `query_parser` (khóa, bậc, học kỳ), bộ lọc, cổng từ chối và bước sinh câu trả lời dùng **câu chuẩn**.

**C. Cổng từ chối** (ứng viên). Cổng tính trên truy vấn thực dùng để truy hồi (câu chuẩn nếu B1/B2; với B2 là điểm của riêng câu chuẩn).
- `G0`: từ chối nếu `dense < 0.4640` HOẶC `bm25 < 18.04` (v1).
- `G1`: từ chối nếu `dense < t_d`.
- `G2`: từ chối nếu `dense < t_d` HOẶC `bm25 / n < t_b`, với `n` = số term BM25 **khác nhau** của truy vấn (sau pyvi, bỏ stopword, gồm term miền như `khoa_38`), tức đúng các term được cộng điểm.

**D. Cache câu trả lời** - không phải ứng viên chất lượng; **tắt khi đánh giá**.

## 3. Chọn ngưỡng cổng mới

Theo đúng quy tắc đã dùng cho v1 (`retrieval_eval.pick_threshold`), trên dev ∪ dev2:
- Câu dương: `expected_behavior = answer`; câu âm: `expected_behavior = refuse`. Câu `ask_clarify` không tham gia.
- Mỗi tín hiệu chọn **riêng**: ngưỡng chặn nhiều câu refuse nhất với điều kiện giữ >= 95% câu answer; hòa thì ngưỡng thấp hơn. G2 ghép hai ngưỡng bằng HOẶC (như v1); báo kèm tỉ lệ chặn nhầm của cổng ghép.
- Tín hiệu lấy từ chính truy vấn của cấu hình đang xét, nên ngưỡng được chọn riêng cho B0, B1, B2.
- Lưu ý: G1/G2 chọn ngưỡng và được chấm trên cùng dev ∪ dev2 nên số trên tập chọn thiên lạc quan so với G0; test2 là phép kiểm không thiên lệch.

## 4. Quy tắc chọn v2

Lưới {B0, B1, B2} × {G0, G1, G2}, chạy end-to-end trên dev ∪ dev2 (A luôn bật cho câu có history; v5_fuzzy, prompt v4, c2 hybrid). Mốc v1 = B0 + G0, A tắt.

1. Ràng buộc (so với v1): số câu refuse bị chặn đúng (`refuse_correct`, đếm câu) giảm không quá **1 câu**; Recall@budget truy hồi trên các câu answer của **dev** giảm không quá **0,02** (truy hồi bằng đúng truy vấn của cấu hình đó).
2. Trong các cấu hình đạt ràng buộc: chọn **accuracy hành vi** cao nhất trên dev ∪ dev2.
3. Hòa accuracy: chọn chi phí thấp hơn; vẫn hòa thì latency p50 thấp hơn.
4. Không cấu hình nào đạt ràng buộc: v2 = A + B0 + G0.

Bảng báo cáo: accuracy, refuse_correct, refuse_wrong, judge trung bình, number_recall, Recall@budget, chi phí, latency p50 - tách dev / dev2 / theo `nhom`. Judge, number_recall, citation_hit định nghĩa như `eval_plan_final.md` mục 3. Trần chi phí của runner `scripts/eval_v2.py`: **2 USD cho chọn, test2 và post-hoc cộng lại** (sổ `data/eval/runs/V2_COST.json`), dry-run trước.

Cách chạy (cố định trước):
- Lời gọi LLM giống hệt nhau (cùng prompt, tham số) giữa các hệ thống chỉ gọi một lần rồi dùng lại; chi phí và latency mỗi hệ thống vẫn tính đủ lời gọi đó. Nhờ vậy khác biệt giữa các ô không do nhiễu sinh của cùng một prompt.
- Embedding câu hỏi dùng cache tạm riêng cho mỗi run để latency không phụ thuộc cache cũ.
- Tín hiệu để chọn ngưỡng lấy bằng đúng đường chạy của pipeline (viết lại, chuẩn hóa, truy hồi). Câu bị chặn trước truy hồi (thông tin cá nhân) không đi qua cổng nên không tham gia chọn ngưỡng. Câu không truy hồi tính Recall@budget = 0.
- v1 được truyền tường minh với mọi cờ v2 tắt, không phụ thuộc `configs/v2.yaml`.

## 5. Test2 và kiểm không thoái lui

- Kiểm trước khi chạy: sha `TEST2_FROZEN.md`, `FROZEN.md` = `docs/frozen/FROZEN_2026-11-29d.md`, tài liệu này đã commit.
- Trên test2 chạy **đúng 2 hệ thống**: v1 và v2 đã chọn. Cùng bộ chỉ số, tách theo `nhom` (không tách theo `source_tag`: nhóm [Người viết] trùng hoàn toàn với `khong_dau`); bootstrap 95% (1000 lần, seed 42) cho accuracy và hiệu ghép cặp v2 − v1.
- v1 và v2 chạy trong cùng một lần bằng một runner, khóa `TEST2_RUN_LOCK` lấy một lần cho cả hai.
- Chạy thêm v2 trên test cũ (120 câu), ghi rõ **post-hoc**, chỉ để kiểm không thoái lui.
- Chỉ chạy một lần; không chạy lại vì kết quả (chỉ chạy lại khi lỗi hạ tầng, ghi lý do vào khóa).

**Kết quả test2 chỉ để báo cáo, không dùng để chọn hay chỉnh tham số.**

## 6. Sau test2

Bật v2 làm cấu hình mặc định của ứng dụng; v1 giữ được bằng cờ trong `configs/v2.yaml`. Kết quả lưu ở `data/eval/runs/<ts>_v2_dev/`, `<ts>_v2_TEST2/`, `<ts>_v2_TEST_posthoc/`.
