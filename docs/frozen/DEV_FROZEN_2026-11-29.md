# DEV_FROZEN — tập câu dev đã chốt

Ghi lúc 2026-11-30T08:42:39. Tập dev dùng để chỉnh tham số retrieval; KHÔNG sửa sau thời điểm này (sửa thì ghi lại file này và báo).

- Số câu dev: **48**
- sha256 (theo id + câu hỏi + user_ctx + expected_behavior + type + doc_type + answer_ref + expected_match + span doc_id/char_start/char_end, sắp theo id): `29af463316c15a03e3ca561d4abc59f7fb1fdccba7b63fcfa10b7ea6614183ce`
- Quy tắc chia: configs/testset.yaml mục `split` (seed 42); câu human vào test, ghi TESTSET_FROZEN sau khi có câu human.

| expected_behavior | doc_type | số câu |
|---|---|---|
| answer | ctdt | 5 |
| answer | hoc_phi | 6 |
| answer | ke_hoach | 4 |
| answer | lich_thi | 2 |
| answer | quy_che | 10 |
| answer | thong_bao | 5 |
| answer | tkb | 2 |
| ask_clarify_or_multi_version | quy_che | 2 |
| ask_clarify_or_multi_version | quy_trinh | 1 |
| refuse | ngoai_pham_vi | 11 |

Id các câu dev: q0004, q0005, q0006, q0007, q0015, q0033, q0034, q0035, q0036, q0037, q0053, q0054, q0055, q0056, q0057, q0058, q0059, q0080, q0081, q0083, q0085, q0086, q0092, q0099, q0100, q0102, q0111, q0115, q0118, q0121, q0127, q0130, q0131, q0132, q0133, q0134, q0135, q0141, q0142, q0143, q0148, q0150, q0155, q0161, q0162, q0165, q0168, q0171
