# TESTSET_FROZEN — tập câu test đã chốt (CHƯA chạy)

Ghi lúc 2026-11-29T15:33:04. Tập test chỉ dùng để báo cáo (xem docs/eval_plan_final.md); không chọn hay chỉnh tham số theo kết quả test.

- Số câu test: **122** (LLM-sinh 102, human 20)
- sha256 (cùng cách tính với DEV_FROZEN.md, sắp theo id): `a5c8b36c37b4621fe1bede7e7a2a45d9a82a65f57fbff73ae662e5ed908ce986`
- Quy tắc chia: configs/testset.yaml mục `split` (seed 42); câu human toàn bộ vào test.

| nhóm | expected_behavior | doc_type | số câu |
|---|---|---|---|
| human | answer | ctdt | 1 |
| human | answer | hoc_bong | 1 |
| human | answer | hoc_phi | 2 |
| human | answer | ke_hoach | 3 |
| human | answer | quy_che | 4 |
| human | answer | quy_trinh | 1 |
| human | answer | thong_bao | 1 |
| human | ask_clarify_or_multi_version | quy_che | 3 |
| human | refuse | ngoai_pham_vi | 4 |
| llm | answer | ctdt | 15 |
| llm | answer | hoc_bong | 2 |
| llm | answer | hoc_phi | 14 |
| llm | answer | ke_hoach | 9 |
| llm | answer | lich_thi | 5 |
| llm | answer | quy_che | 24 |
| llm | answer | quy_trinh | 1 |
| llm | answer | thong_bao | 12 |
| llm | answer | tkb | 5 |
| llm | ask_clarify_or_multi_version | quy_che | 3 |
| llm | ask_clarify_or_multi_version | quy_trinh | 1 |
| llm | refuse | ngoai_pham_vi | 11 |

Id các câu test: q0001, q0002, q0008, q0009, q0010, q0011, q0012, q0013, q0014, q0016, q0017, q0018, q0019, q0020, q0022, q0023, q0024, q0025, q0026, q0031, q0032, q0042, q0043, q0044, q0045, q0046, q0047, q0048, q0049, q0050, q0051, q0052, q0060, q0061, q0062, q0063, q0065, q0066, q0067, q0068, q0069, q0070, q0071, q0072, q0073, q0074, q0075, q0076, q0078, q0087, q0088, q0091, q0092, q0093, q0094, q0095, q0096, q0101, q0103, q0104, q0105, q0106, q0107, q0108, q0109, q0112, q0113, q0114, q0117, q0119, q0120, q0125, q0128, q0129, q0136, q0137, q0140, q0144, q0145, q0146, q0147, q0149, q0150, q0153, q0154, q0156, q0157, q0158, q0159, q0160, q0163, q0166, q0167, q0169, q0172, q0173, q0174, q0175, q0176, q0177, q0178, q0179, qh_001, qh_002, qh_003, qh_004, qh_005, qh_006, qh_007, qh_008, qh_009, qh_010, qh_011, qh_012, qh_013, qh_014, qh_015, qh_016, qh_017, qh_018, qh_019, qh_020
