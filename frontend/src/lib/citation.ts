/** Chuẩn hóa dữ liệu trích dẫn để hiển thị (backend thật và mock dùng định dạng hơi khác nhau). */

/**
 * Vị trí trong văn bản. Backend trả breadcrumb "Tên văn bản > Chương > Điều > Khoản" (bỏ đoạn tên văn bản
 * vì đã hiện ở tiêu đề); mock trả "Chương 3 › Điều 14".
 */
export function locSegments(loc: string | undefined): string[] {
  if (!loc) return [];
  if (loc.includes(" > ")) {
    const parts = loc.split(" > ").map((p) => p.trim()).filter(Boolean);
    return parts.slice(1);
  }
  return loc.split("›").map((p) => p.trim()).filter(Boolean);
}

/** Đoạn trích của backend có thể mở đầu bằng "[breadcrumb] " — bỏ đi cho dễ đọc. */
export function cleanExcerpt(text: string | undefined): string {
  if (!text) return "";
  return text.replace(/^\s*\[[^\]]* > [^\]]*\]\s*/, "");
}
