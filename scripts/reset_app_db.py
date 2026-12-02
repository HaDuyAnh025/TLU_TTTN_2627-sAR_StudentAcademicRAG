"""Làm sạch dữ liệu ứng dụng trước buổi demo: sao lưu data/app/app.db rồi xóa toàn bộ hội thoại, tin nhắn, phản hồi, hàng chờ (giữ schema).

    python scripts/reset_app_db.py          # chỉ đếm, KHÔNG đổi gì
    python scripts/reset_app_db.py --yes    # sao lưu thành app.db.bak-<ts> rồi xóa

Không đụng file đã tải lên (data/uploads_pending/) và data/eval/feedback_candidates.jsonl. Nên tắt backend trước khi chạy.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

TABLES = ("feedback", "messages", "conversations", "upload_queue")   # bảng con trước


def counts(db: sqlite3.Connection) -> dict[str, int]:
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES if t in have}


def backup(db: sqlite3.Connection, path: Path) -> Path:
    """Dùng API backup của SQLite (gồm cả dữ liệu còn trong file -wal; chép file thường sẽ thiếu)."""
    base = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    dst, i = base, 1
    while dst.exists():
        i += 1
        dst = base.with_name(f"{base.name}-{i}")
    out = sqlite3.connect(str(dst))
    try:
        db.backup(out)
    finally:
        out.close()
    return dst


def reset(path: Path, yes: bool) -> int:
    if not path.exists():
        print(f"Không có {path}: không cần làm gì.")
        return 0
    db = sqlite3.connect(str(path), timeout=10)
    try:
        before = counts(db)
        print(f"{path}: " + ", ".join(f"{t}={n}" for t, n in before.items()))
        if not yes:
            print("CHƯA làm gì. Thêm --yes để sao lưu rồi xóa.")
            return 2
        bak = backup(db, path)
        print(f"Đã sao lưu: {bak}")
        with db:   # một giao dịch: lỗi giữa chừng thì không xóa gì
            for t in before:
                db.execute(f"DELETE FROM {t}")
        db.execute("VACUUM")
        print("Đã xóa. Còn lại: " + ", ".join(f"{t}={n}" for t, n in counts(db).items()))
        return 0
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--yes", action="store_true", help="thật sự sao lưu rồi xóa")
    ap.add_argument("--db", type=Path, help="mặc định theo configs/app.yaml: db_path")
    a = ap.parse_args(argv)
    path = a.db
    if path is None:
        from rag.config import load_config
        path = ROOT / load_config("app")["db_path"]
    return reset(path, a.yes)


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    raise SystemExit(main())
