"""Mở giao diện duyệt câu hỏi đánh giá (xem docs/HUONG_DAN_DUYET.md, mục "Duyệt bộ câu hỏi đánh giá retrieval").

  python scripts/review_testset.py --reviewer "Tên bạn"
  python scripts/review_testset.py --reviewer "Tên bạn" --shard 2/3 --file data/eval/questions.jsonl
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rag.evaluation import testset_ui as U  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reviewer", default="", help="tên người duyệt (ghi vào review.reviewer)")
    ap.add_argument("--shard", default="1/1", help="K/N: hàng đợi riêng của người thứ K trong N người (chia theo thứ tự id)")
    ap.add_argument("--file", help="questions.jsonl (mặc định data/eval/questions.jsonl)")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--import-suggestions", metavar="FILE", help="nhập đề xuất từ .xlsx/.csv (cột id, de_xuat, cau_hoi_moi, dap_an_moi, expected_behavior_moi, user_ctx_khoa_moi, ly_do) rồi thoát; KHÔNG đổi trạng thái duyệt")
    ap.add_argument("--sheet", default=None, help='sheet của file .xlsx: tên sheet, "all" = mọi sheet (sheet sau ghi đè sheet trước); mặc định sheet đầu')
    ap.add_argument("--clear-suggestions", nargs="?", const="*", metavar="SOURCE", help="xóa đề xuất chưa xác nhận (của SOURCE, hoặc tất cả) rồi thoát")
    ap.add_argument("--source", default="", help="tên nguồn đề xuất, ví dụ chatbot (bắt buộc khi nhập); nguồn chứa 'ghi_de' ghi đè nguồn khác")
    a = ap.parse_args()
    k, n = (int(x) for x in a.shard.split("/"))
    if not (1 <= k <= n):
        raise SystemExit("--shard phải dạng K/N với 1 <= K <= N")
    store = U.default_store(a.reviewer, (k, n), Path(a.file) if a.file else None)
    if a.clear_suggestions:
        n = store.clear_suggestions(None if a.clear_suggestions == "*" else a.clear_suggestions)
        print(f"Đã xóa {n} đề xuất chưa xác nhận")
        return
    if a.import_suggestions:
        if not a.source:
            raise SystemExit("Thiếu --source")
        r = store.import_suggestions(Path(a.import_suggestions), a.source, a.sheet)
        print(f"Sheet đã đọc: {r['sheets']}")
        print(f"Đã nhập {r['imported']}/{r['rows']} đề xuất từ {a.import_suggestions} (nguồn {a.source}); thay thế đề xuất cũ: {r['replaced']}; giữ đề xuất ghi đè: {r['kept_override']}")
        for e in r["errors"]:
            print(f"  LỖI sheet {e.get('sheet')} dòng {e['dong']} id={e['id']}: {e['loi']}")
        return
    U.serve(store, a.port, not a.no_browser)


if __name__ == "__main__":
    main()
