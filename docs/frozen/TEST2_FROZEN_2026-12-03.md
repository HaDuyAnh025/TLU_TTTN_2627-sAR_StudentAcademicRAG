# TEST2_FROZEN — bộ câu riêng test2 đã chia và chốt (CHƯA chạy hệ thống)

Ghi lúc 2026-12-03T17:08:49. dev2 dùng để chỉnh; test2 chỉ để báo cáo, không chọn hay chỉnh tham số theo kết quả test2. Không thuộc DEV_FROZEN / TESTSET_FROZEN.

- Số câu dev2: **15**; sha256 dev2: `d11e58e97075531bf745d9bbf3669ca5662745d466b5e9cc7c9b5e12f266a464`
- Số câu test2: **25**; sha256 test2: `db97d00073cff54bbaba4b8968c795b54d39f5d463d854ed8848d3ba3a5eb971`
- sha256 tính trên: id + câu hỏi + user_ctx + expected_behavior + type + doc_type + answer_ref + expected_match + span doc_id/char_start/char_end + nhom + source_tag + history, sắp theo id
- Quy tắc chia: configs/testset.yaml mục `test2_split` {'seed': 42, 'dev_n': 15, 'min_dev_per_nhom': 1}
- Câu Loại / Không chắc (không tính): không có

| nhom | expected_behavior | source_tag | dev2 | test2 | tổng |
|---|---|---|---|---|---|
| khong_dau | answer | Người viết | 2 | 4 | 6 |
| khong_dau | refuse | Người viết | 2 | 2 | 4 |
| viet_tat | answer | AI viết | 2 | 3 | 5 |
| viet_tat | ask_clarify | AI viết | 1 | 2 | 3 |
| viet_tat | refuse | AI viết | 1 | 1 | 2 |
| ngan | answer | AI viết | 1 | 2 | 3 |
| ngan | ask_clarify | AI viết | 1 | 2 | 3 |
| tiep_noi | answer | AI viết | 2 | 2 | 4 |
| tiep_noi | ask_clarify | AI viết | 0 | 1 | 1 |
| tiep_noi | refuse | AI viết | 0 | 1 | 1 |
| ngoai_pham_vi | refuse | AI viết | 3 | 5 | 8 |
| **tổng** | | | **15** | **25** | **40** |

Id dev2: t2_002, t2_006, t2_008, t2_009, t2_012, t2_013, t2_015, t2_019, t2_022, t2_025, t2_027, t2_030, t2_034, t2_035, t2_039

Id test2: t2_001, t2_003, t2_004, t2_005, t2_007, t2_010, t2_011, t2_014, t2_016, t2_017, t2_018, t2_020, t2_021, t2_023, t2_024, t2_026, t2_028, t2_029, t2_031, t2_032, t2_033, t2_036, t2_037, t2_038, t2_040
