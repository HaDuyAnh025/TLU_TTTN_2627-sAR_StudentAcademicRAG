# Luật làm giao diện cho repo sAR (Next.js 16)

## Stack
- frontend/: Next.js 16 App Router + TypeScript, route trong frontend/src/app/.
- ĐỌC frontend/AGENTS.md trước khi code: đó là hướng dẫn cho đúng phiên bản Next đang cài. Không viết theo API Next cũ.
- Cache Components đang bật: component có state/sự kiện phải có 'use client'; useSearchParams và dữ liệu động phải bọc <Suspense>.
- Tailwind CSS v4: token khai báo trong @theme ở src/app/globals.css, lấy giá trị từ
  docs/ui-design/design-tokens/tokens.css. KHÔNG tự đặt màu mới, không dùng màu Tailwind mặc định (blue-500...).
- Font: next/font/google Be_Vietnam_Pro, weight 400/500/600/700, subsets vietnamese + latin.
- Icon: lucide-react. Hộp thoại: @radix-ui/react-dialog. Gộp class: clsx. Logo: public/logo-mark.svg.

## Thiết kế chuẩn
- docs/ui-design/SPEC.md (bắt buộc), docs/ui-design/screenshots/*.png (ảnh chuẩn),
  docs/ui-design/prototype/ (bản chạy thử để xem tương tác).
- Giao diện tiếng Việt, <html lang="vi">.
- Mọi nút phải chuyển trang, mở hộp thoại hoặc hiện toast (mục 5 SPEC). Lỗi form báo ngay tại ô nhập.

## Không được làm
- KHÔNG sửa src/rag/, data/, configs/, .env, requirements*.txt, tests/.
- Chỉ sửa app/ (backend) ở giai đoạn nối API và phải liệt kê thay đổi cho tôi duyệt trước.
- KHÔNG copy docs/ui-design/prototype/dc-lite.js vào frontend.

## Cách làm
- Claude Code chạy lệnh qua Git Bash trên Windows: dùng cú pháp bash; đường dẫn có dấu cách và tiếng Việt phải đặt trong dấu nháy.
- Gọi API qua src/services/; giai đoạn đầu dùng src/services/mock.ts theo interface mục 6 SPEC.
- Xong mỗi màn: chạy npm run dev trong frontend/, mở localhost:3000, so với ảnh trong screenshots/, sửa chỗ lệch.
- Cuối mỗi giai đoạn chạy npm run lint và npm run build trong frontend/, phải không lỗi.
- Trả lời bằng tiếng Việt.

## Quy tắc dữ liệu

### FROZEN và quy trình đổi dữ liệu
- Mỗi lần ghi `data/processed/chunks/FROZEN.md` mới, chép sang `docs/frozen/FROZEN_<YYYY-MM-DD>.md` và commit (cùng ngày ghi trong FROZEN.md).
- KHÔNG chạy lại chunking khi đang index. Quy trình đổi dữ liệu theo đúng thứ tự: chunking → FROZEN mới → index → (nếu đã có test set) định vị lại span.
- Index (`scripts/ingest.py --stage index`) và bộ chấm chỉ chạy khi sha256 các file chunk khớp `data/processed/chunks/FROZEN.md`. Lệch thì dừng, không dùng `--no-frozen-check` cho lần chạy thật.

### File và thư mục không được đụng
- KHÔNG sửa `data/interim/extract/` (niêm phong), `data/interim/corrected*/` và mọi thư mục/file `*_backup_*`.
- KHÔNG commit `data/` và `.env` (đã nằm trong `.gitignore`); không in khóa API ra log hay màn hình.

### Git
- KHÔNG `git push --force` lên `main`.
- `git pull` trước khi bắt đầu làm; nếu có thay đổi chưa commit của phần khác thì chỉ `git add` đúng file của mình.

### File thuộc từng phần (chỉ sửa trong phần của mình)
| Phần | File / thư mục |
|---|---|
| Chunking | `src/rag/chunking/`, `src/rag/ingestion/` |
| Embedding + retrieval | `src/rag/embedding/`, `src/rag/retrieval/` |
| Test set | `src/rag/evaluation/`, `data/eval/`, `scripts/gen_testset.py`, `scripts/eval_retrieval.py` |
