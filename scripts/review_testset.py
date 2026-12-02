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
    ap.add_argument("--import-human", metavar="FILE", help="nhập câu người viết từ .csv/.xlsx (cột cau_hoi, dap_an, expected_behavior, user_ctx_khoa, ghi_chu): source=human, pending, chưa có span; rồi thoát")
    ap.add_argument("--sheet", default=None, help='sheet của file .xlsx: tên sheet, "all" = mọi sheet (sheet sau ghi đè sheet trước); mặc định sheet đầu')
    ap.add_argument("--import-test2", metavar="FILE", help="nhập bộ câu riêng test2 vào paths.test2 (không đụng questions.jsonl) rồi thoát")
    ap.add_argument("--clear-suggestions", action="store_true", help="xóa đề xuất chưa xác nhận của --source (không có --source: tất cả) rồi thoát")
    ap.add_argument("--auto-checks", action="store_true", help="chạy 2 kiểm tra tự động (danh sách sinh viên; tài liệu sắp trùng) - chỉ báo, ghi auto_check, không sửa")
    ap.add_argument("--source", default="", help="tên nguồn đề xuất, ví dụ chatbot (bắt buộc khi nhập); nguồn chứa 'ghi_de' ghi đè nguồn khác")
    a = ap.parse_args()
    k, n = (int(x) for x in a.shard.split("/"))
    if not (1 <= k <= n):
        raise SystemExit("--shard phải dạng K/N với 1 <= K <= N")
    store = U.default_store(a.reviewer, (k, n), Path(a.file) if a.file else None)
    if a.clear_suggestions:
        n = store.clear_suggestions(a.source or None)
        print(f"Đã xóa {n} đề xuất chưa xác nhận" + (f" của nguồn '{a.source}'" if a.source else " (mọi nguồn)"))
        return
    if a.auto_checks:
        from rag.evaluation import testset as T
        rep = store.run_auto_checks(T.testset_config()["auto_checks"])
        print(f"a. span trong bảng danh sách sinh viên (nên Loại): {len(rep['danh_sach_sv'])} câu: {rep['danh_sach_sv']}")
        print(f"   trong đó đề xuất hiện tại đã là Loại: {len(rep['da_la_loai'])}; chưa là Loại: {sorted(set(rep['danh_sach_sv']) - set(rep['da_la_loai']))}")
        print(f"b. span thuộc tài liệu sắp trung_voi: tìm thấy ở bản còn giữ {len(rep['chuyen_span'])} câu: {rep['chuyen_span']}; không tìm thấy {len(rep['khong_tim_thay'])} câu: {rep['khong_tim_thay']}")
        return
    if a.import_test2:
        from rag.evaluation import testset as T
        paths = T.testset_config()["paths"]
        t2 = U.Store(paths["test2"], paths["test2_log"], paths["test2"].parent / "testset_ui", reviewer=a.reviewer)
        r = t2.import_test2(Path(a.import_test2))
        print(f"Đã nhập {r['imported']}/{r['rows']} câu vào {paths['test2']} (bỏ qua id đã có: {r['bo_qua_da_co']})")
        for e in r["errors"]:
            print(f"  LỖI dòng {e['dong']}: {e['loi']}")
        return
    if a.import_human:
        r = store.import_human(Path(a.import_human))
        print(f"Đã nhập {r['imported']}/{r['rows']} câu người viết (bỏ qua trùng {r['bo_qua_trung']}): {r['ids']}")
        for e in r["errors"]:
            print(f"  LỖI dòng {e['dong']}: {e['loi']}")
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
    U.serve(store, a.port, not a.no_browser, sets={} if a.file else U.extra_sets(a.reviewer))


if __name__ == "__main__":
    main()
