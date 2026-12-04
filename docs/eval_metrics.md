# Định nghĩa chỉ số đánh giá retrieval

Áp dụng cho mọi cấu hình (c1, c2, c2_novlm, c3) và mọi chế độ (dense, bm25, hybrid, hybrid_rerank, hybrid_rerank_fused). Cài đặt: `score_question` trong `src/rag/evaluation/retrieval_eval.py`. Định nghĩa này chốt trước lần chấm đầu tiên.

## Span đáp án

Mỗi câu hỏi có một hoặc nhiều span đáp án: (`doc_id`, `char_start`, `char_end`, `quote`) trên văn bản gốc `data/processed/docs/<doc_id>.txt`. Chunk và span so sánh theo tọa độ ký tự trong cùng văn bản.

## Độ phủ cộng dồn

Với một span S và một danh sách chunk C1..Cr (theo thứ tự xếp hạng), **độ phủ** là

```
phủ(S; C1..Cr) = |S ∩ (hợp các Ci có cùng doc_id với S)| / |S|     (đếm theo ký tự)
```

Chunk khác `doc_id` không góp phần. Các chunk chồng lấn nhau không bị đếm hai lần (lấy hợp khoảng). Span được tính là **trúng** khi độ phủ >= 0,5. Không yêu cầu một chunk đơn lẻ phải phủ đủ: một span bị chia ra nhiều chunk liền kề vẫn trúng nếu hợp của chúng đủ 50%.

Ngoại lệ: cấu hình `c2_novlm` (không khớp tọa độ vì bảng VLM đã được thay) dùng độ phủ theo **token nội dung** của `quote` (bỏ từ dừng): tỉ lệ token của quote có trong hợp token các chunk cùng `doc_id`, ngưỡng cũng 0,5.

## Chỉ số

| Chỉ số | Định nghĩa |
|---|---|
| Hạng đạt của span | Số r nhỏ nhất sao cho phủ(S; C1..Cr) >= 0,5 (không có thì span chưa đạt). |
| Recall@k (k = 1, 3, 5) | Span trúng nếu hạng đạt <= k, tức hợp các chunk top-k cùng `doc_id` phủ >= 50% span. Câu `expected_match = "any"`: 1 nếu có ít nhất một span trúng, ngược lại 0. Các câu còn lại: tỉ lệ span trúng (câu một span cho 0 hoặc 1). |
| MRR | 1 / r, với r là hạng của chunk đầu tiên mà khi cộng dồn tới chunk đó, độ phủ đạt >= 50%. `any`: r nhỏ nhất trong các span. Còn lại: r lớn nhất, tức hạng mà mọi span đều đã đạt. Không đạt thì 0. |
| Recall@budget | Như Recall@k nhưng trên tập mục thực sự vào context sau ngân sách 1500 token (không xét thứ hạng). C3 dùng khoảng của parent; mục bị cắt bớt được thu hẹp theo tỉ lệ chữ còn lại. |

## Quy tắc nhiều span (`expected_match`)

- `"any"` (span là các phương án thay thế, ví dụ cùng nội dung ở nhiều phiên bản hoặc bản sao tài liệu): trúng nếu **bất kỳ** span nào đạt.
- Mặc định: **mọi** span đều phải đạt. MRR dùng hạng mà tất cả span đã đạt; Recall@k báo tỉ lệ span đạt trong top-k.

## Chia dev/test

Quy tắc trong `configs/testset.yaml` (mục `split`), seed cố định; câu đã có `split` được giữ nguyên.

- Phân tầng theo `expected_behavior` × `doc_type`. `answer`: 30% dev / 70% test. `refuse`: 50% / 50%.
- Câu người viết (`source: human`): toàn bộ vào test.
- Các câu cùng `doc_id` của span đầu (cùng thông báo, cùng đợt) vào cùng một split, để dev và test không chia sẻ cùng tài liệu.
- **Ngoại lệ `ask_clarify_or_multi_version`:** không gom theo `doc_id`. Nếu có ít nhất 2 câu loại này (không tính câu human) thì ít nhất 1 câu vào dev (kể cả câu ghim), các câu còn lại vào test; câu vào dev chọn theo seed. Lý do: cần ít nhất 1 câu ở dev để so các chế độ quyết định đa phiên bản; các câu này thường chung tài liệu chính nên gom theo `doc_id` sẽ dồn hết vào test và dev không có câu nào.
- **Quy tắc chung: câu đã được sửa nhãn sau khi xem đầu ra hệ thống thì luôn ở dev.**
- **Câu ghim vào dev (`pinned_dev`):** câu đã được sửa nhãn (hoặc kiểm lại nhãn) sau khi xem đầu ra của hệ thống trên dev thì luôn ở dev, kể cả khi quy tắc chia sẽ đưa nó vào test, vì nhãn đó đã chịu ảnh hưởng của kết quả chạy; đưa vào test là rò rỉ. Danh sách hiện tại: q0092, q0150 (cả hai đổi nhãn sang ask_clarify_or_multi_version sau phân tích lỗi dev). Với ngoại lệ ask_clarify, `dev_count` là số tối thiểu câu ở dev, câu ghim được tính vào.
- Chỉnh tham số chỉ trên dev. Tập test chỉ chạy một lần cuối (`--split test --final`).

## Lưu ý khi báo cáo

- Mọi cấu hình dùng cùng một định nghĩa. Chunk nhỏ (C1, C2) được lợi vì một span cần nhiều chunk liền kề, nhưng Recall@k chỉ tăng nếu các chunk đó đều nằm trong top-k.
- Câu `refuse` không chấm Recall/MRR; chúng chỉ dùng để vẽ đường cong ngưỡng từ chối.
- Tham số chỉnh trên tập dev; tập test chỉ chạy một lần cuối (`--split test --final`).
