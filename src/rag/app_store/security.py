"""Đăng nhập quản trị: một tài khoản từ .env (ADMIN_USERNAME, ADMIN_PASSWORD_HASH bcrypt), JWT HS256 tự dựng bằng hmac (không phụ thuộc gói jwt).
Không log mật khẩu/token. Hết hạn mặc định 8 giờ."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

# hash giả để luôn tốn thời gian bcrypt khi sai tên đăng nhập (tránh lộ tên đăng nhập qua thời gian phản hồi)
_DUMMY_HASH = "$2b$12$C6UzMDM.H6dfI/f/IKcEeO4wQ9s7hZ1yZgXq3pV0F2Qk9Jr8o2rN6"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(secret: str, username: str, hours: float = 8.0, now: float | None = None) -> str:
    now = time.time() if now is None else now
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps({"sub": username, "iat": int(now), "exp": int(now + hours * 3600)}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(secret.encode("utf-8"), f"{head}.{body}".encode("ascii"), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def verify_token(secret: str, token: str, now: float | None = None) -> dict | None:
    """Trả payload nếu chữ ký đúng (HS256) và chưa hết hạn, ngược lại None."""
    try:
        head_s, body_s, sig_s = token.split(".")
        head = json.loads(_unb64(head_s))
        if head.get("alg") != "HS256":
            return None
        want = hmac.new(secret.encode("utf-8"), f"{head_s}.{body_s}".encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(want, _unb64(sig_s)):
            return None
        body = json.loads(_unb64(body_s))
        if float(body["exp"]) < (time.time() if now is None else now):
            return None
        return body
    except Exception:  # noqa: BLE001
        return None


class AdminAuth:
    def __init__(self, username: str | None, password_hash: str | None, secret: str | None, hours: float = 8.0) -> None:
        self.username, self.password_hash, self.secret, self.hours = username, password_hash, secret, hours

    @classmethod
    def from_env(cls, hours: float = 8.0) -> "AdminAuth":
        return cls(os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD_HASH"), os.environ.get("JWT_SECRET"), hours)

    @property
    def configured(self) -> bool:
        return bool(self.username and self.password_hash and self.secret and len(self.secret) >= 16)

    def login(self, username: str, password: str) -> str | None:
        """Trả JWT nếu đúng, None nếu sai. Luôn chạy bcrypt một lần."""
        import bcrypt
        ok_user = hmac.compare_digest((username or "").encode("utf-8"), (self.username or "").encode("utf-8"))
        h = (self.password_hash or _DUMMY_HASH).encode("ascii")
        try:
            ok_pw = bcrypt.checkpw((password or "").encode("utf-8")[:72], h)
        except ValueError:
            ok_pw = False
        if ok_user and ok_pw:
            return make_token(self.secret, self.username, self.hours)
        return None

    def check(self, token: str | None) -> dict | None:
        return verify_token(self.secret, token) if (self.configured and token) else None
