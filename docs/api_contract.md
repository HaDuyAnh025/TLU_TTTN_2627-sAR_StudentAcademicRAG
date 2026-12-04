# Hợp đồng API backend (FastAPI) cho frontend Next.js

Nguồn: `docs/ui-design/SPEC.md` mục 6 và kiểu của frontend `frontend/src/lib/types.ts`. Mã: `app/routes.py`, `src/rag/app_store/`. Phần **(mở rộng)** là chỗ khác/thêm so với SPEC.

Chạy: `uvicorn app.main:app --port 8000` (từ thư mục gốc repo). Frontend đặt `NEXT_PUBLIC_API_BASE=http://localhost:8000`. CORS mặc định cho `http://localhost:3000` (ghi đè bằng `APP_CORS_ORIGINS`).
Phần đóng băng không đổi: c2 + hybrid RRF (không rerank), cổng từ chối `dense < 0.4640 HOẶC bm25 < 18.04`, `v5_json_quote` + `fuzzy`, prompt v4. Từ v2 ứng dụng thêm tiền xử lý câu hỏi (mục 3b). Định dạng `POST /api/ask` và `GET /api/health` giữ nguyên.

## 1. Kiểu dữ liệu

```ts
type SourceType = 'pdf' | 'web';
interface Citation { n: number; doc_id: string; chunk_id: string; title: string; type: SourceType;
  file?: string; url?: string; page?: number | string; loc?: string;
  excerpt_before?: string; excerpt_highlight: string; excerpt_after?: string; rerank_score?: number; }
interface AnswerMessage {
  message_id: string; conversation_id: string; question: string; answer: string; citations: Citation[];
  status: 'ok' | 'no_source' | 'need_khoa';                       // (mở rộng) thêm 'need_khoa'
  created_at: string;
  reason?: 'low_score' | 'not_in_context' | 'personal_info' | 'quote_not_in_context';   // (mở rộng) khi status = 'no_source'
  clarify?: { prompt: string; options: { label: string; khoa_tu: number | null; khoa_den: number | null; value: number }[] };  // (mở rộng) khi status = 'need_khoa'
  refusal_kind?: 'personal_info' | 'out_of_scope' | 'not_found';  // (mở rộng) khi status = 'no_source'; `answer` là mẫu cố định theo loại
  related_questions?: string[];                                    // (mở rộng) luôn []
  user_ctx: UserCtx;                                               // (mở rộng) ngữ cảnh đã dùng cho câu này; {} nếu không có
  feedback?: { vote: 'up' | 'down'; reason?: FeedbackReason; note?: string };
}
type FeedbackReason = 'wrong_info' | 'irrelevant_source' | 'missing_info' | 'outdated' | 'other';
interface FeedbackIn { message_id: string; session_id: string; vote: 'up' | 'down'; reason?: FeedbackReason; note?: string }
interface FeedbackOut { feedback_id: string; status: 'received' }
interface ConversationSummary { conversation_id: string; title: string; updated_at: string }
interface ConversationDetail { conversation_id: string; title: string; user_ctx: UserCtx; messages: AnswerMessage[] }  // user_ctx (mở rộng): ngữ cảnh đang lưu cho hội thoại
interface UserCtx { khoa?: number; bac_dao_tao?: string }
```

`DocumentRow`, `DocumentDetail`, `Chunk`, `RetrieveTestHit`, `AdminFeedbackItem`, `FeedbackStats`, `DocumentListResponse`, `ChunkListResponse`, `AdminFeedbackList` đúng như `frontend/src/lib/types.ts`.

Quy ước ánh xạ hành vi pipeline -> `status`: `answer`/`multi_version` -> `ok`; `refuse` -> `no_source` (+`reason`); `ask_clarify` -> `need_khoa` (+`clarify`).
`reason`: `low_score` (cổng độ liên quan, gồm không có kết quả), `not_in_context` (mô hình/hậu kiểm cho rằng văn bản không trả lời được; gồm `citation_failed`), `personal_info`, `quote_not_in_context`.
**Phân loại từ chối (`refusal_kind`)** - chỉ đổi cách trình bày ở tầng API, không đổi việc pipeline trả lời hay từ chối; `/api/ask` không đổi. Cấu hình và câu chữ: `configs/refusals.yaml`.

| `refusal_kind` | Khi nào (xét theo thứ tự) | `answer` |
|---|---|---|
| `personal_info` | `reason = personal_info` | không tra cứu thông tin cá nhân |
| `out_of_scope` | (`reason = low_score` và `max_dense_cosine < 0.40`) hoặc câu hỏi nhắc "đại học / ĐH / học viện / cao đẳng + Tên viết hoa" khác Thăng Long | chỉ trả lời học vụ của Trường Đại học Thăng Long; không gợi ý phòng ban |
| `not_found` | mọi `no_source` còn lại | chưa tìm thấy + phòng phụ trách theo `doc_type` của chunk top-1 (`hoc_phi` -> Phòng Tài chính - Kế toán; `quy_che/ctdt/ke_hoach/lich_thi/tkb/quy_trinh` -> Phòng Đào tạo; `hoc_bong` -> Phòng Công tác Chính trị - Sinh viên; khác/không có -> Phòng Tiếp sinh viên) + gợi ý hỏi cụ thể hơn |

Khi `status = no_source`, `answer` không dùng câu chữ của mô hình và `citations = []`. Tin nhắn lưu trước khi có trường này không có `refusal_kind`.

`clarify.options` lấy từ `configs/version_groups.yaml` + `doc_meta`: ví dụ "Khóa 37 trở về trước" (`value` 37), "Khóa 38" (38), "Khóa 39 trở đi" (39). `value` = `khoa_tu` nếu có, ngược lại `khoa_den`.
`citations` chỉ gồm các `[k]` xuất hiện trong **phần nội dung** của `answer` (mục "Nguồn:" do mô hình ghi không tính), giữ đúng số `k`. `excerpt_highlight` <= 500 ký tự (ưu tiên đoạn chứa con số có trong câu trả lời), `excerpt_before/after` <= 120 ký tự. `rerank_score` = điểm fusion (RRF) của chunk, không phải điểm reranker (mặc định không rerank).

## 2. Sinh viên

| Endpoint | Ghi chú |
|---|---|
| `POST /api/chat` `{session_id, conversation_id?, question, user_ctx?}` -> `AnswerMessage` | `user_ctx?: {khoa?: number, bac_dao_tao?: string}` **(mở rộng)**. Không có `conversation_id` -> tạo hội thoại mới (title = câu hỏi cắt ở ranh giới từ, <= 60 ký tự kể cả "..." khi bị cắt). Khóa trong `user_ctx` được lưu vào hội thoại, các câu sau tự dùng và được trả lại trong `user_ctx` (khóa chỉ nhắc trong nội dung câu hỏi không được lưu; tin nhắn tạo trước khi có trường này trả `{}`). Header `Accept: text/event-stream` -> SSE (xem dưới), ngược lại JSON |
| `GET /api/conversations?session_id=` -> `ConversationSummary[]` | mới nhất trước |
| `GET /api/conversations/{id}?session_id=` -> `ConversationDetail` | **(mở rộng)** SPEC chưa ghi. Không kèm tin nhắn đã bị thay thế bởi "tạo lại" |
| `DELETE /api/conversations/{id}?session_id=` | **xóa hẳn** hội thoại, tin nhắn và phản hồi liên quan; session khác -> 404 |
| `DELETE /api/conversations?session_id=` -> `{ok, deleted}` | xóa hẳn mọi hội thoại của session (như trên) |
| `GET /api/privacy-info` -> `{title, retention_days, sections: [{heading, paragraphs[]}]}` | **(mở rộng)** lưu gì, giữ bao lâu, cách xóa; để trang chính sách hiển thị |
| `POST /api/feedback` `FeedbackIn` -> `FeedbackOut` | một message một feedback / session (gửi lại thì cập nhật) |
| `POST /api/messages/{id}/regenerate` `{session_id}` -> `AnswerMessage` | **(mở rộng)** cùng câu hỏi, cùng ngữ cảnh; lưu message mới, message cũ được đánh dấu `replaced_by`. Cũng hỗ trợ SSE |
| `GET /api/files/{doc_id}?page=` | PDF `inline`; `page` chỉ để frontend mở `#page=`, backend bỏ qua. Xem quy tắc dữ liệu cá nhân bên dưới |

### Quyền riêng tư của lịch sử
- Xóa hội thoại xóa hẳn tin nhắn và phản hồi. Bản ghi đã ghi vào `data/eval/feedback_candidates.jsonl` (`in_test_set`) giữ nguyên.
- Hội thoại không có tin nhắn mới quá `retention_days` (`configs/app.yaml`, mặc định 30; `<= 0` là tắt) bị xóa hẳn khi backend khởi động và mỗi 24 giờ.
- Trước khi lưu, mã sinh viên (A + 5 chữ số) và số điện thoại trong tiêu đề, `question`, `answer`, ghi chú phản hồi được thay bằng `***`. Pipeline nhận câu hỏi gốc; phản hồi của `POST /api/chat` trả bản chưa che, còn `GET /api/conversations/{id}` trả bản đã che (số điện thoại phòng ban trong câu trả lời cũ cũng bị che). `regenerate` dùng câu hỏi đã che, **trừ** tin nhắn đã bị từ chối vì `personal_info`: backend lưu cờ này (và `refusal_kind`) trên tin nhắn, khi tạo lại thì trả đúng lời từ chối đó dưới `message_id` mới mà không gọi pipeline (không tốn chi phí, vẫn tính hạn mức số câu/phút).
- Hội thoại bị xóa trong lúc đang trả lời: không lưu, trả `404 not_found`.

### SSE của `POST /api/chat`
Các event (`event:` + `data:` JSON): `status` `{phase: retrieving|deciding|generating|checking}`, `delta` `{text}`, `done` (`AnswerMessage` đầy đủ), `error` `{code, message}`.
**Chỉ stream câu trả lời ĐÃ QUA hậu kiểm**: các `status` đến trong lúc pipeline chạy; chỉ khi pipeline (kể cả hậu kiểm) xong mới phát các `delta` (~20 ký tự, cắt tại khoảng trắng; nối lại đúng bằng `answer`), cuối cùng là `done`. Lỗi phát sinh trước khi bắt đầu stream (404/429/503) trả mã HTTP bình thường, không phải event.

### `GET /api/files/{doc_id}` và dữ liệu cá nhân
- Tài liệu `in_scope=false` **hoặc** có vùng `excluded_pii` (7 thông báo khóa luận NN Anh trong FROZEN_2026-11-29d; đọc từ `procedural_drop_report.csv`): KHÔNG phục vụ file gốc; `302` tới URL công khai trên `thanglong.edu.vn` nếu `doc_meta` có, ngược lại `404`.
- Tài liệu là trang web -> `302` tới URL (chỉ host `thanglong.edu.vn`).
- PDF/DOCX/ảnh: phục vụ từ `data/raw/files` (`configs/app.yaml: raw_files_dir`); chỉ nhận `doc_id` có trong `doc_meta`, trạng thái `hieu_luc`/`het_hieu_luc`, có trong index; đường dẫn đã resolve phải nằm TRONG thư mục gốc (chống path traversal). Còn lại `404`.

## 3. Quản trị (`/api/admin/*`, Bearer JWT, trừ login)

| Endpoint | Ghi chú |
|---|---|
| `POST /api/admin/login` `{username, password}` -> `{access_token, token_type}` | một tài khoản từ `.env`: `ADMIN_USERNAME`, `ADMIN_PASSWORD_HASH` (bcrypt), `JWT_SECRET`; JWT HS256 hết hạn 8 giờ. Sai -> `401 invalid_credentials`. Tạo hash: `python scripts/hash_admin_password.py` |
| `GET /api/admin/documents?q&category&status` -> `{items, stats, total}` | dựng từ `doc_meta` (in_scope) + chunk C2 + hàng chờ upload; `total` không phụ thuộc bộ lọc |
| `GET /api/admin/documents/{id}` -> `DocumentDetail` | **(mở rộng)** |
| `GET /api/admin/documents/{id}/status`, `GET .../chunks?type&q&page&cursor&limit` | `cursor` là vị trí bắt đầu (chuỗi số); `page` lọc theo số trang |
| `POST /api/admin/documents` (multipart `file` + `title, category, effective_date, replace_existing` hoặc JSON `{url, ...}`) -> `DocumentRow` | **chỉ xếp hàng** vào `data/uploads_pending/` + `upload_queue` (status `processing`, step 1), KHÔNG chunk/index. <= 25 MB; pdf/docx/png/jpg (`type` chỉ có `PDF`/`Web`/`Ảnh` theo SPEC nên docx hiện là `PDF`). `error_message` ghi chú chờ pipeline offline |
| `POST /api/admin/documents/{id}/reindex`, `DELETE /api/admin/documents/{id}` | `409 frozen_index` (kho đóng băng). Ngoại lệ: `DELETE` một mục còn trong hàng chờ (`up_*`) xóa được |
| `POST /api/admin/retrieve-test` `{question, doc_id?}` -> `{items: RetrieveTestHit[], max_dense_cosine, max_bm25, gate: 'pass'\|'blocked', gate_reason}` | c2 + hybrid; `gate*` là **(mở rộng)**; `excerpt` <= 500 ký tự |
| `GET /api/admin/feedback?tab=all\|down\|up\|unhandled` -> `{items, stats, unhandled_wrong_count}` | `unhandled` = đánh giá Sai chưa xử lý |
| `PATCH /api/admin/feedback/{id}` `{handled?, in_test_set?}` -> `AdminFeedbackItem` | `in_test_set: false->true` ghi thêm một dòng vào `data/eval/feedback_candidates.jsonl` (KHÔNG đụng `questions.jsonl`) |
| `GET /api/admin/feedback/export.csv` | UTF-8 có BOM; cột `chunk_da_dung` chỉ gồm `tên tài liệu / trang N` (không điểm, không chunk_id) |

## 3b. Tính năng v2 (cờ trong `configs/v2.yaml`; ứng dụng đang bật: A + b1 + g0 + cache)
`app_enabled: false` thì ứng dụng chạy lại v1. `/api/ask` dùng cùng pipeline với `/api/chat`.
Không đổi hợp đồng. Khi bật: `POST /api/chat` gửi tối đa 3 câu hỏi trước của hội thoại (bản đã che, bỏ câu `personal_info`) cho bước viết lại câu; câu viết lại / câu chuẩn được ghi (đã che) vào `retrieval_meta`; cache câu trả lời (TTL 7 ngày, không dùng khi tạo lại, không cache câu cá nhân, câu hỏi lại khóa hay câu có mã sinh viên / số điện thoại). Cache được tra trước bằng câu người dùng gõ (+ `user_ctx` + các câu trước) nên câu lặp lại không gọi LLM; trượt thì tra tiếp theo câu chuẩn. Trong cùng một hội thoại các câu trước đã khác đi nên câu lặp lại thường chỉ trúng theo câu chuẩn. `/api/ask` không có history và không dùng cache.

## 4. Mã lỗi
Mọi lỗi của các endpoint trên là JSON `{code, message}` (tiếng Việt, không lộ stack trace/khóa). `/api/ask` giữ định dạng cũ `{detail}`. Lỗi không lường trước ở bất kỳ endpoint nào khác cũng trả `500 internal_error` dạng JSON (có header CORS).

| HTTP | code | Khi nào |
|---|---|---|
| 401 | `unauthorized` | thiếu/sai/hết hạn token quản trị |
| 401 | `invalid_credentials` | sai tên đăng nhập hoặc mật khẩu |
| 404 | `not_found` | hội thoại/tin nhắn/tài liệu/phản hồi không tồn tại hoặc thuộc session khác |
| 404 | `file_not_available` | không có file gốc để phục vụ |
| 409 | `frozen_index` | reindex / xóa tài liệu đã index |
| 413 / 415 | `file_too_large` / `unsupported_type` | upload quá 25 MB / sai định dạng |
| 422 | `invalid_request` | dữ liệu vào không hợp lệ |
| 429 | `rate_limited` | quá 20 câu hỏi/phút/session (chat + regenerate) |
| 500 | `internal_error` | lỗi xử lý |
| 503 | `budget_exceeded` | vượt trần chi phí LLM trong ngày (`configs/app.yaml: daily_budget_usd`, mặc định 2 USD) |
| 503 | `llm_unavailable` / `admin_not_configured` | hết hạn mức LLM / chưa cấu hình quản trị |

## 5. Ví dụ curl
```bash
B=http://localhost:8000
# chat (JSON)
curl -s $B/api/chat -H 'Content-Type: application/json' -d '{"session_id":"sess_demo01","question":"Học phí học lại khóa 38 là bao nhiêu?","user_ctx":{"khoa":38}}'
# chat (SSE)
curl -N $B/api/chat -H 'Content-Type: application/json' -H 'Accept: text/event-stream' -d '{"session_id":"sess_demo01","question":"..."}'
# hội thoại
curl -s "$B/api/conversations?session_id=sess_demo01"
curl -s "$B/api/conversations/conv_xxx?session_id=sess_demo01"
curl -s -X DELETE "$B/api/conversations/conv_xxx?session_id=sess_demo01"
curl -s -X DELETE "$B/api/conversations?session_id=sess_demo01"
# phản hồi / tạo lại / file
curl -s $B/api/feedback -H 'Content-Type: application/json' -d '{"message_id":"msg_xxx","session_id":"sess_demo01","vote":"down","reason":"wrong_info"}'
curl -s -X POST $B/api/messages/msg_xxx/regenerate -H 'Content-Type: application/json' -d '{"session_id":"sess_demo01"}'
curl -sI "$B/api/files/drive-1-2ATglHKBdlpCv7Qda6nUjbuQItzMOjf?page=1"
# quản trị
TOKEN=$(curl -s $B/api/admin/login -H 'Content-Type: application/json' -d '{"username":"admin","password":"..."}' | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")
H="Authorization: Bearer $TOKEN"
curl -s "$B/api/admin/documents?category=quy_che&status=indexed" -H "$H"
curl -s "$B/api/admin/documents/drive-xxx" -H "$H"
curl -s "$B/api/admin/documents/drive-xxx/chunks?type=table&limit=5" -H "$H"
curl -s "$B/api/admin/documents/drive-xxx/status" -H "$H"
curl -s $B/api/admin/documents -H "$H" -F file=@don.pdf -F title="Mẫu đơn" -F category=quy_trinh
curl -s $B/api/admin/documents -H "$H" -H 'Content-Type: application/json' -d '{"url":"https://thanglong.edu.vn/vi/thong-bao/x","title":"TB","category":"thong_bao"}'
curl -s -X POST $B/api/admin/documents/drive-xxx/reindex -H "$H"      # 409 frozen_index
curl -s -X DELETE $B/api/admin/documents/up_xxx -H "$H"                # xóa mục còn trong hàng chờ
curl -s $B/api/admin/retrieve-test -H "$H" -H 'Content-Type: application/json' -d '{"question":"Học phí học lại?","doc_id":"drive-xxx"}'
curl -s "$B/api/admin/feedback?tab=unhandled" -H "$H"
curl -s -X PATCH $B/api/admin/feedback/fb_xxx -H "$H" -H 'Content-Type: application/json' -d '{"handled":true,"in_test_set":true}'
curl -s $B/api/admin/feedback/export.csv -H "$H" -o feedback.csv
```

## 6. Lưu ý vận hành và khác biệt đã biết
- Làm sạch dữ liệu ứng dụng trước demo: `python scripts/reset_app_db.py --yes` (sao lưu `app.db.bak-<ts>` rồi xóa hội thoại, tin nhắn, phản hồi, hàng chờ; không có `--yes` thì chỉ đếm).
- SQLite (ứng dụng và cache embedding) chạy WAL, dùng được từ nhiều luồng; sao chép DB phải kèm file `-wal` hoặc dùng script trên.
- Dữ liệu ứng dụng: SQLite `data/app/app.db` (bảng `conversations`, `messages`, `feedback`, `upload_queue`); nằm trong `data/` nên bị gitignore. Xóa hội thoại là xóa hẳn; chi phí theo ngày nằm ở bảng `usage_ledger` (không có nội dung) nên xóa hội thoại không đặt lại hạn mức. Bản sao lưu `app.db.bak-*` không bị tự xóa.
- Cổng từ chối của pipeline đóng băng (`dense < 0.4640 HOẶC bm25 < 18.04`) làm một số câu ngắn trong phạm vi bị trả `no_source/low_score` (ví dụ "Học phí học lại khóa 38 là bao nhiêu?": cosine 0,668 nhưng bm25 15,6). Đây là hành vi đã chốt trên dev, backend không đổi.
- `rerank_score` của citation là điểm fusion RRF (cỡ 0,02-0,04), không phải xác suất.
- `user_ctx.bac_dao_tao` do người dùng khai nên lọc chặt (xem `docs`/`configs/retrieval.yaml`); câu hỏi nhắc bậc khác sẽ thắng và lọc nới.
