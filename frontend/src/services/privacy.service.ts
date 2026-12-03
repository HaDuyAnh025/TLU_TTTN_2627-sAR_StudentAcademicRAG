/**
 * Chính sách dữ liệu. Trang /privacy hiển thị nội dung tĩnh dưới đây; khi backend có
 * GET /api/privacy-info trả đúng dạng PrivacyInfo thì dùng nội dung của backend.
 */
import { USE_MOCK, apiJson } from "./api";

export interface PrivacySection {
  heading: string;
  paragraphs: string[];
}

export interface PrivacyInfo {
  title: string;
  updated_at?: string;
  sections: PrivacySection[];
}

export const STATIC_PRIVACY_INFO: PrivacyInfo = {
  title: "Chính sách dữ liệu",
  sections: [
    {
      heading: "Không cần đăng nhập",
      paragraphs: [
        "Bạn không cần tài khoản. Trình duyệt tạo một mã ngẫu nhiên và lưu trên máy bạn để hiển thị lại lịch sử trò chuyện.",
      ],
    },
    {
      heading: "Dữ liệu được lưu",
      paragraphs: [
        "Máy chủ lưu ẩn danh câu hỏi, câu trả lời và nguồn trích dẫn, khóa bạn chọn, cùng đánh giá Đúng/Sai kèm lý do và ghi chú (nếu có).",
        "Dữ liệu được dùng để hiển thị lịch sử và cải thiện hệ thống. Người quản trị xem được những câu hỏi và câu trả lời đã được đánh giá.",
      ],
    },
    {
      heading: "Thời gian lưu",
      paragraphs: [
        "Câu hỏi được lưu ẩn danh và tự xóa sau 30 ngày không hoạt động: hội thoại không có tin nhắn mới quá 30 ngày bị xóa hẳn.",
      ],
    },
    {
      heading: "Dịch vụ bên ngoài",
      paragraphs: [
        "Câu hỏi của bạn được gửi tới dịch vụ OpenAI để tìm văn bản liên quan và soạn câu trả lời.",
      ],
    },
    {
      heading: "Xóa dữ liệu",
      paragraphs: [
        "Bạn có thể dùng “Xóa hội thoại” hoặc “Xóa toàn bộ lịch sử”. Xóa vĩnh viễn, không khôi phục được.",
        "Riêng phản hồi đã được quản trị viên đưa vào bộ kiểm thử được giữ ẩn danh.",
      ],
    },
    {
      heading: "Lưu ý",
      paragraphs: [
        "Không nhập thông tin cá nhân (họ tên, mã sinh viên, điểm, số điện thoại…) vào câu hỏi hay ghi chú.",
      ],
    },
  ],
};

function isPrivacyInfo(value: unknown): value is PrivacyInfo {
  const info = value as Partial<PrivacyInfo> | null;
  return (
    typeof info?.title === "string" &&
    Array.isArray(info.sections) &&
    info.sections.length > 0 &&
    info.sections.every(
      (s) =>
        typeof s?.heading === "string" &&
        Array.isArray(s.paragraphs) &&
        s.paragraphs.every((p) => typeof p === "string"),
    )
  );
}

/** GET /api/privacy-info — null nếu chạy mock, chưa có endpoint hoặc dữ liệu khác dạng. */
export async function getPrivacyInfo(): Promise<PrivacyInfo | null> {
  if (USE_MOCK) return null;
  try {
    const info = await apiJson<unknown>("/api/privacy-info");
    return isPrivacyInfo(info) ? info : null;
  } catch {
    return null;
  }
}
