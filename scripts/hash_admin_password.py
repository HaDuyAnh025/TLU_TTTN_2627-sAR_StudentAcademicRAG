"""Tạo bcrypt hash cho ADMIN_PASSWORD_HASH trong .env. Nhập mật khẩu qua getpass (không hiện, không ghi log); chỉ in hash.

    python scripts/hash_admin_password.py
"""
from __future__ import annotations

import getpass
import sys


def main() -> int:
    import bcrypt
    pw = getpass.getpass("Mật khẩu quản trị: ")
    if len(pw) < 8:
        print("Mật khẩu quá ngắn (tối thiểu 8 ký tự).", file=sys.stderr)
        return 1
    if getpass.getpass("Nhập lại: ") != pw:
        print("Hai lần nhập không khớp.", file=sys.stderr)
        return 1
    print(bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt()).decode("ascii"))
    print("-> dán vào .env: ADMIN_PASSWORD_HASH=<chuỗi trên>  (nhớ đặt thêm ADMIN_USERNAME và JWT_SECRET)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
