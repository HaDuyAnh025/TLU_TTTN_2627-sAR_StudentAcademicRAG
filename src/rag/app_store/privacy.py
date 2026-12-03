"""Che dữ liệu cá nhân TRƯỚC KHI LƯU vào DB ứng dụng, và nội dung GET /api/privacy-info.

Câu gửi tới pipeline và câu trả lời trả về ngay cho người hỏi KHÔNG bị che; chỉ bản lưu bị che.
"""
from __future__ import annotations

import re

MASK = "***"
STUDENT_ID = re.compile(r"(?<![0-9A-Za-zÀ-ỹ])[Aa]\d{5}(?![0-9A-Za-zÀ-ỹ])")        # mã sinh viên: A + 5 chữ số
# số điện thoại VN: 0 hoặc +84/84 + 9-10 chữ số, cho phép một dấu cách/chấm/gạch giữa các chữ số
PHONE = re.compile(r"(?<![\w.,/-])(?:\+84|84|0)(?:[ .\-]?\(?\d\)?){9,10}(?![\w/]|[.,]\d)")


def mask(text: str | None) -> str | None:
    if not text:
        return text
    return PHONE.sub(MASK, STUDENT_ID.sub(MASK, text))


def info(retention_days: int, cache_days: int | None = None) -> dict:
    """Dạng frontend đọc: {title, sections: [{heading, paragraphs}]} (+ retention_days). Nội dung phải khớp hành vi thật của backend."""
    keep = (f"Hội thoại không hoạt động quá {retention_days} ngày được tự động xóa hẳn (kiểm tra khi máy chủ khởi động và mỗi 24 giờ)."
            if retention_days > 0 else "Hội thoại được giữ cho tới khi bạn xóa.")
    sections = [
        ("Không cần đăng nhập", ["Bạn không cần tài khoản. Trình duyệt tạo một mã ngẫu nhiên và lưu trên máy bạn để hiển thị lại lịch sử trò chuyện."]),
        ("Dữ liệu được lưu", [
            "Máy chủ lưu mã ngẫu nhiên của trình duyệt, tiêu đề hội thoại, câu hỏi, câu trả lời, nguồn trích dẫn, khóa và bậc đào tạo bạn chọn, đánh giá và ghi chú (nếu có).",
            "Mã sinh viên (A và 5 chữ số) và số điện thoại được thay bằng *** trước khi lưu, kể cả trong câu trả lời lưu lại.",
            "Người quản trị xem được câu hỏi và câu trả lời của những tin nhắn có đánh giá.",
        ]),
        ("Thời gian lưu", [keep]),
        ("Dịch vụ bên ngoài", ["Câu hỏi của bạn (chưa che) được gửi tới dịch vụ OpenAI để tìm văn bản liên quan và soạn câu trả lời."]),
        ("Xóa dữ liệu", [
            "Bạn có thể xóa một hội thoại hoặc toàn bộ lịch sử. Tin nhắn và đánh giá liên quan bị xóa hẳn, không khôi phục được.",
            "Riêng đánh giá đã được quản trị viên đưa vào bộ kiểm thử thì bản sao câu hỏi và câu trả lời (đã che) vẫn được giữ.",
            "Chi phí xử lý theo ngày và dấu vết kỹ thuật không chứa nội dung (mã băm, vector của câu hỏi) không bị xóa theo.",
        ]),
        ("Lưu ý", ["Không nhập thông tin cá nhân (họ tên, mã sinh viên, điểm, số điện thoại…) vào câu hỏi hay ghi chú."]),
    ]
    if cache_days:   # chỉ khi cache câu trả lời đang bật
        sections[4][1].append(f"Câu trả lời (không kèm câu hỏi) có thể được giữ trong bộ nhớ đệm tối đa {cache_days} ngày để trả lời nhanh câu hỏi trùng.")
    return {"title": "Chính sách dữ liệu", "retention_days": retention_days, "sections": [{"heading": h, "paragraphs": ps} for h, ps in sections]}
