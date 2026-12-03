# Trợ lý Học vụ — Frontend

Giao diện web cho hệ thống RAG tra cứu thông tin học vụ (sinh viên không cần đăng nhập; trang quản trị cần đăng nhập).
Next.js 16 (App Router, Cache Components) + TypeScript + Tailwind CSS v4. Có hai chế độ dữ liệu:
**mock** (mặc định, dữ liệu mẫu trong `src/services/mock.ts`) và **thật** (`NEXT_PUBLIC_USE_MOCK=false`, gọi FastAPI theo
[`../docs/api_contract.md`](../docs/api_contract.md)).

Thiết kế chuẩn: [`../docs/ui-design/SPEC.md`](../docs/ui-design/SPEC.md), ảnh trong `../docs/ui-design/screenshots/`,
kế hoạch kiến trúc [`../docs/ui-design/PLAN.md`](../docs/ui-design/PLAN.md). Lưu ý:
Next.js 16 khác bản cũ — đọc `node_modules/next/dist/docs/` trước khi viết code).

## Cài đặt và chạy

Yêu cầu: Node.js 20+ và npm.

```bash
cd frontend
npm install
npm run dev      # http://localhost:3000
npm run lint     # ESLint, phải không lỗi
npm run build    # build production, phải không lỗi
npm run start    # chạy bản build
```

## Chạy với backend thật

```bash
# 1. Qdrant đang chạy; backend (từ thư mục gốc repo), tài khoản quản trị lấy từ .env
pip install -r requirements.txt -r requirements-app.txt
uvicorn app.main:app --port 8000
# 2. Frontend
cd frontend
NEXT_PUBLIC_USE_MOCK=false npm run dev     # PowerShell: $env:NEXT_PUBLIC_USE_MOCK="false"; npm run dev
```

Backend cho phép CORS từ `http://localhost:3000` (đổi bằng `APP_CORS_ORIGINS`).

## Biến môi trường

Đặt trong `frontend/.env.local` (file này bị git bỏ qua). Mọi biến đều có tiền tố `NEXT_PUBLIC_` nên **lộ ra trình duyệt**, không đặt bí mật.

| Biến | Mặc định | Tác dụng |
|---|---|---|
| `NEXT_PUBLIC_API_BASE` | rỗng | URL gốc của FastAPI, ví dụ `http://localhost:8000` (cần khi chạy chế độ thật). |
| `NEXT_PUBLIC_USE_MOCK` | bật (khác `"false"`) | `false` = mọi service gọi API thật. |
| `NEXT_PUBLIC_MOCK_ERROR` | không đặt | Chỉ ở mock: đặt `true` để giả lập lỗi. Cần khởi động lại `npm run dev` sau khi đổi. |

## Tài khoản quản trị

- **Chế độ thật:** `ADMIN_USERNAME` / `ADMIN_PASSWORD_HASH` trong `.env` ở thư mục gốc (tạo hash: `python scripts/hash_admin_password.py`).
- **Chỉ ở mock:** `admin` / `admin123` (nằm trong `src/services/mock.ts`, không có tác dụng với backend thật).

Token lưu ở `localStorage` khóa `sar_admin_token`; backend trả 401 thì tự đăng xuất và về trang đăng nhập.

## Dữ liệu mẫu

Trạng thái mock lưu trong `localStorage` với tiền tố `sar_mock_` (hội thoại, tin nhắn, đánh giá, tài liệu, phản hồi).
Muốn đưa về dữ liệu mẫu ban đầu: mở `/dev/components` → nút **Reset dữ liệu mẫu** (hoặc xóa các khóa `sar_mock_*` trong DevTools).
`session_id` của sinh viên lưu ở khóa `sar_session_id`.

## Các route

| Route | Màn | Ghi chú |
|---|---|---|
| `/` | Màn 1 — chào + gợi ý câu hỏi | Gửi câu hỏi → tạo hội thoại → chuyển `/c/[id]` |
| `/c/[conversationId]` | Màn 2 — chat + panel nguồn | Trả lời hiện dần, đánh giá Đúng/Sai, tạo lại, xem PDF |
| `/privacy` | Chính sách dữ liệu | Đọc `GET /api/privacy-info` khi backend có; trước đó dùng nội dung tĩnh trong `services/privacy.service.ts` |
| `/admin/login` | A1 — đăng nhập quản trị | |
| `/admin` | — | Chuyển sang `/admin/documents` |
| `/admin/documents` | A2 — kho tài liệu | Thêm / lọc / Re-index / Xóa, tiến trình 4 bước |
| `/admin/documents/[docId]` | A3 — chi tiết tài liệu | Chunk, thử truy xuất, Re-index, Xóa |
| `/admin/feedback` | A4 — phản hồi | Danh sách + chi tiết, xử lý, bộ test, xuất CSV |
| `/dev/components` | Trang kiểm thử thành phần | **Chỉ khi chạy dev**; bản production trả 404 |

Các route `/admin/*` (trừ `/admin/login`) nằm trong nhóm `(protected)`: `AdminAuthGuard` chuyển về `/admin/login` khi chưa có token.
Chúng đặt `export const instant = false` vì nội dung chỉ hiện sau khi đọc token ở client.

## Bố cục và màn hẹp

Từ 1024px: sidebar cạnh nội dung. Dưới 1024px: sidebar xếp trên nội dung. Màn 2 chỉ dùng 3 cột (sidebar | chat | panel nguồn) từ 1280px;
hẹp hơn thì panel nguồn nằm dưới khung chat. Bảng tài liệu cuộn ngang trong khung.

## Cấu trúc thư mục

```text
frontend/
├─ public/logo-mark.svg
└─ src/
   ├─ app/
   │  ├─ layout.tsx                 # <html lang="vi">, font Be Vietnam Pro, ToastProvider
   │  ├─ globals.css                # Tailwind v4 @theme (token từ docs/ui-design/design-tokens/tokens.css)
   │  ├─ (student)/                 # layout có SidebarStudent
   │  │  ├─ page.tsx                # /
   │  │  └─ c/[conversationId]/     # /c/[id] (page + loading)
   │  ├─ admin/
   │  │  ├─ login/page.tsx
   │  │  └─ (protected)/            # layout: AdminAuthGuard + SidebarAdmin
   │  │     ├─ documents/ (page, [docId]/page + loading)
   │  │     └─ feedback/page.tsx
   │  └─ dev/components/page.tsx    # chỉ dev
   ├─ components/
   │  ├─ ui/        # Button, Input/Textarea/Select, Badge, Chip, StatCard, Toast, Dialog, BrandLogo
   │  ├─ layout/    # SidebarStudent, SidebarAdmin
   │  ├─ student/   # WelcomeView, QuestionComposer, ConversationView, ChatThread, AnswerCard,
   │  │             # SourceCard, CitationBadge, SourcePanel, PdfViewerDialog, FeedbackWrongForm
   │  ├─ admin/     # AdminLoginForm, AdminAuthGuard, DocumentStatusToaster, DocumentsView,
   │  │             # AddDocumentForm, DocumentsTable, DocumentDetailView, ChunkListPanel,
   │  │             # RetrieveTestPanel, FeedbackManager
   │  └─ dev/       # DevComponentsView
   ├─ lib/          # types, constants, storage, date-groups, markdown, citation, use-return-focus
   └─ services/     # api (cấu hình), chat.service, admin.service, mock (dữ liệu + xử lý giả lập)
```

## Quy ước

- Giao diện tiếng Việt; component có state/sự kiện đặt `'use client'` ở ranh giới nhỏ nhất.
- Màu, cỡ chữ, bo góc chỉ dùng token trong `globals.css` (bảng màu mặc định của Tailwind đã bị chặn).
- Mọi nút phải chuyển trang, mở hộp thoại hoặc hiện toast; lỗi form báo ngay tại ô nhập (`role="alert"`).
- Gọi dữ liệu qua `src/services/`, không import `mock.ts` trực tiếp từ component (trừ trang `/dev/components`).

## Hành vi ở chế độ thật

- **Hội thoại mới:** màn 1 chuyển sang `/c/new-<uuid>` (câu hỏi giữ trong `sessionStorage`); `POST /api/chat` không kèm
  `conversation_id` tạo hội thoại, URL đổi thành `/c/conv_…`.
- **`session_id`:** UUID tạo một lần, lưu `localStorage` (`sar_session_id`).
- **Trạng thái câu trả lời:** `ok`, `no_source` (câu riêng khi `reason=personal_info`), `need_khoa` (nút chọn khóa; khóa đã chọn
  lấy từ `user_ctx` của API, `sar_khoa_<conversation_id>` trong `localStorage` chỉ là dự phòng).
- **Kho tài liệu đóng băng:** re-index/xóa nhận `409 frozen_index` (hiện như thông báo); tải lên chỉ vào hàng chờ.
- **Không hiển thị điểm:** `rerank_score` là điểm RRF, chỉ dùng thứ hạng.

## Dữ liệu người dùng

Sinh viên không đăng nhập. Ở chế độ thật, câu hỏi, câu trả lời và đánh giá được **lưu ẩn danh trên máy chủ**; trình duyệt chỉ giữ
`session_id`. (Ở chế độ mock, mọi thứ nằm trong `localStorage`.)

Chữ trên giao diện (sidebar, hộp thoại xóa, `/privacy`) cam kết **lưu tối đa 30 ngày** và **xóa vĩnh viễn**. Chỉ dùng thật khi
backend đã có đủ:

- tự xóa dữ liệu quá hạn 30 ngày;
- xóa hội thoại là xóa hẳn (tin nhắn, đánh giá); bản sao đã đưa vào bộ kiểm thử được giữ và trang `/privacy` nói rõ điều đó;
- `GET /api/privacy-info` trả `{title, updated_at?, sections: [{heading, paragraphs: string[]}]}` (dạng frontend đang đọc).

## Giới hạn đã biết

- Danh sách tài liệu không phân trang (khoảng 380 dòng).
- Rời trang khi đang chờ trả lời thì request vẫn chạy tiếp (không hủy để tránh tạo trùng hội thoại); tải lại trang lúc đó sẽ gửi lại câu hỏi.
- "Đổi khóa" rồi tải lại trang trước khi hỏi câu tiếp theo sẽ quay về khóa cũ (backend chỉ lưu khóa khi có câu hỏi).
