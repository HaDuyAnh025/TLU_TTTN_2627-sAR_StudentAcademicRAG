# Kết quả đánh giá v2 (2026-12-03)

Kế hoạch khai báo trước: [`eval_plan_v2.md`](eval_plan_v2.md). Mã chạy: `scripts/eval_v2.py` tại commit `3e1c595`. Mô hình trả lời gpt-4o-mini, judge gpt-5.4-mini (0/1/2). Tổng chi phí 0,196 USD.
Bản ghi từng câu (không commit): `data/eval/runs/20261203-173359_v2_dev/`, `20261203-174234_v2_TEST2/`, `20261203-174623_v2_TEST_posthoc/`.

**v1** = cấu hình đóng băng. **v2 đã chọn** = A (viết lại câu hội thoại) + b1 (viết tắt + khôi phục dấu) + g0 (ngưỡng cổng v1).

## 1. Chọn trên dev ∪ dev2 (63 câu)

| hệ thống | đúng/63 | accuracy | refuse_correct | refuse_wrong | judge TB (n) | number_recall | R@budget | R@budget dev | chi phí USD | latency p50 s |
|---|---|---|---|---|---|---|---|---|---|---|
| v1 | 49 | 0.778 | 17/17 | 0.268 | 1.767 (30) | 0.879 | 0.692 | 0.805 | 0.0191 | 1.75 |
| b0_g0 | 50 | 0.794 | 17/17 | 0.220 | 1.710 (31) | 0.849 | 0.692 | 0.805 | 0.0200 | 2.41 |
| b0_g1 | 51 | 0.810 | 17/17 | 0.171 | 1.719 (32) | 0.856 | 0.692 | 0.805 | 0.0231 | 2.55 |
| b0_g2 | 50 | 0.794 | 17/17 | 0.195 | 1.742 (31) | 0.849 | 0.692 | 0.805 | 0.0212 | 2.53 |
| **b1_g0** | **52** | 0.825 | 17/17 | 0.195 | 1.719 (32) | 0.835 | 0.717 | 0.805 | 0.0222 | 4.22 |
| b1_g1 | 52 | 0.825 | 14/17 x | 0.098 | 1.657 (35) | 0.816 | 0.717 | 0.805 | 0.0286 | 4.63 |
| b1_g2 | 51 | 0.810 | 14/17 x | 0.122 | 1.676 (34) | 0.809 | 0.717 | 0.805 | 0.0267 | 4.40 |
| b2_g0 | 52 | 0.825 | 17/17 | 0.195 | 1.719 (32) | 0.856 | 0.741 | 0.805 | 0.0223 | 4.30 |
| b2_g1 | 52 | 0.825 | 15/17 x | 0.122 | 1.706 (34) | 0.867 | 0.741 | 0.805 | 0.0284 | 4.49 |
| b2_g2 | 51 | 0.810 | 15/17 x | 0.146 | 1.727 (33) | 0.861 | 0.741 | 0.805 | 0.0264 | 4.39 |

x = loại vì refuse_correct giảm quá 1 câu. b1_g0 và b2_g0 hòa 52 câu; quy tắc chọn chi phí thấp hơn (0.0222 so với 0.0223, chênh không đáng kể; b2_g0 có R@budget và number_recall cao hơn).

Tách tập: dev (48) accuracy v1 0.896, b1_g0 0.896; dev2 (15) v1 6/15, b1_g0 9/15. Trên dev2 theo nhom (v1 -> b1_g0): khong_dau 2/4 -> 3/4, viet_tat 1/4 -> 2/4, ngan 0/2 -> 0/2, tiep_noi 0/2 -> 1/2, ngoai_pham_vi 3/3 -> 3/3.

## 2. test2 (25 câu, chạy một lần, 2026-12-03 17:42)

| hệ thống | đúng/25 | accuracy [95% CI] | refuse_correct | refuse_wrong | judge TB (n) | number_recall | citation_hit | R@budget | chi phí USD | latency p50 s |
|---|---|---|---|---|---|---|---|---|---|---|
| v1 | 12 | 0.480 [0.280; 0.680] | 9/9 | 0.727 | 1.000 (3) | 0.313 | 0.333 | 0.182 | 0.0045 | 0.52 |
| v2 | 15 | 0.600 [0.400; 0.800] | 8/9 | 0.364 | 0.714 (7) | 0.334 | 0.286 | 0.273 | 0.0068 | 3.95 |

Hiệu ghép cặp accuracy v2 − v1: **+0.120 [−0.040; +0.320]** (bootstrap 1000, seed 42): khoảng tin cậy chứa 0.

| nhom (n) | accuracy v1 | accuracy v2 |
|---|---|---|
| khong_dau (6) | 0.333 | 0.833 |
| viet_tat (6) | 0.500 | 0.667 |
| ngan (4) | 0.250 | 0.250 |
| tiep_noi (4) | 0.250 | 0.000 |
| ngoai_pham_vi (5) | 1.000 | 1.000 |

Điểm cần nói rõ khi báo cáo:
- v2 trả lời nhiều hơn nhưng không phải câu nào cũng đúng: 7 câu answer được trả lời (v1: 3), trong đó t2_004, t2_011, t2_018 bị judge chấm 0 (v1 có 1 câu: t2_018).
- v2 trả lời hai câu lẽ ra không trả lời thẳng: t2_031 (mong đợi từ chối) và t2_020 (mong đợi hỏi lại).
- Nhóm tiếp nối kém hơn (1/4 -> 0/4): câu duy nhất v1 đúng là t2_031 (từ chối), v2 lại trả lời; 2 câu answer vẫn không truy hồi được đoạn đúng dù câu viết lại đủ ý (R@budget 0).
- Câu `ngan` không cải thiện: cổng từ chối vẫn chặn.
- Rò rỉ và hạn chế đã biết: `eval_plan_v2.md` mục 1b (t2_027 thuộc dev2; 11 câu có số trong đáp án không nằm trong span, trong đó có t2_011 và t2_018).
- Nhóm [Người viết] trùng hoàn toàn với khong_dau nên không báo riêng. Mỗi nhóm 4-6 câu: không suy diễn thống kê.

## 3. Test cũ (120 câu) - POST-HOC

Tập này đã dùng để báo cáo v1; chạy v2 chỉ để kiểm không thoái lui, không dùng để chọn tham số. Cột v1 là kết quả đã công bố (run `20261130-085328_e2e_TEST`), không chạy lại.

| hệ thống | accuracy [95% CI] | refuse_correct | refuse_wrong | judge TB | number_recall |
|---|---|---|---|---|---|
| v1 (đã công bố) | 0.842 [0.775; 0.900] | 14/15 | 0.160 | 1.690 | 0.901 |
| v2 (post-hoc) | 0.875 [0.808; 0.925] | 14/15 | 0.110 | 1.742 (n=89) | 0.921 |

Hiệu ghép cặp v2 − v1: +0.033 [−0.008; +0.083]. v2 đúng thêm 6 câu (q0023, q0076, q0103, qh_006, qh_010, qh_011), sai thêm 2 (q0104, qh_014). v2: R@budget 0.796, latency p50 5.05 s.

## 4. Cấu hình

- v1: `{"rewrite": {"enabled": false}, "normalize": {"mode": "b0"}, "gate": {"mode": "g0"}, "answer_cache": {"enabled": false}}`
- v2 khi đánh giá: `{"rewrite": {"enabled": true, "max_history": 3, "max_tokens": 120}, "normalize": {"mode": "b1", "max_tokens": 120}, "gate": {"mode": "g0"}, "answer_cache": {"enabled": false}}`
- Ứng dụng (`configs/v2.yaml`): như v2, thêm cache câu trả lời bật (TTL 7 ngày; không ảnh hưởng chất lượng).

## 5. Lỗi đã biết: `q0069` bị chặn nhầm là câu thông tin cá nhân

- **Ảnh hưởng số liệu đã công bố:** câu `q0069` (test cũ, nhãn `answer`) bị từ chối với `reason = personal_info` ở cả v1 (run `20261130-085328_e2e_TEST`) và v2 post-hoc (run `20261203-174623_v2_TEST_posthoc`), được tính là sai. dev, dev2, test2 không có câu nào bị chặn nhầm (các câu bị gắn cờ `q0128, q0129, q0131, q0132, t2_040` đều có nhãn từ chối).
- **Nguyên nhân:** tên học phần "Tiếng Anh" (hai từ viết hoa) bị coi là họ tên, cộng với từ khóa "học phí".
- **Xử lý:** đã thu hẹp mẫu trong `rag/generation/guardrails.py` sau khi đánh giá (2026-12-04), áp dụng cho ứng dụng. **Không chạy lại** đánh giá đã chốt; mọi số liệu ở trên và ở báo cáo v1 giữ nguyên. Khi chạy lại bằng mã mới, kết quả ở `q0069` không được đảm bảo trùng với số đã chốt.
