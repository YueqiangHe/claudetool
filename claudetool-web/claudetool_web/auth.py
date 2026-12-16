from __future__ import annotations

import base64
import ctypes
import ctypes.util
from dataclasses import dataclass
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
import uuid


WEB_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,31}$")
SYS_USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,32}$")


def _load_or_create_secret(data_dir: Path) -> bytes:
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_path = data_dir / "auth_secret.key"
    if secret_path.is_file():
        raw = secret_path.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    secret = secrets.token_bytes(32)
    temp = secret_path.with_suffix(".tmp." + uuid.uuid4().hex[:8])
    temp.write_bytes(secret)
    temp.chmod(0o600)
    temp.replace(secret_path)
    return secret


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def sign_token(secret: bytes, payload: dict, ttl_seconds: int) -> str:
    now = int(time.time())
    full = dict(payload)
    full["iat"] = now
    full["exp"] = now + ttl_seconds
    raw = json.dumps(full, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = _b64u_encode(raw)
    sig = _b64u_encode(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_token(secret: bytes, token: str | None, expected_kind: str) -> dict | None:
    if not token or "." not in token:
        return None
    body, sig = token.split(".", 1)
    expected_sig = _b64u_encode(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        payload = json.loads(_b64u_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("kind") != expected_kind:
        return None
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        return None
    return payload


# --- Linux PAM authentication via ctypes (Python 3.10 - 3.14+ stdlib compatible) ---

class _PamMessage(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class _PamResponse(ctypes.Structure):
    _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]


_CONV_FUNC = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.POINTER(_PamMessage)),
    ctypes.POINTER(ctypes.POINTER(_PamResponse)),
    ctypes.c_void_p,
)


class _PamConv(ctypes.Structure):
    _fields_ = [("conv", _CONV_FUNC), ("appdata_ptr", ctypes.c_void_p)]


_PAM_LIBS_LOCK = threading.Lock()
_PAM_LIBS: tuple[ctypes.CDLL, ctypes.CDLL] | None = None


def _get_pam_libs() -> tuple[ctypes.CDLL, ctypes.CDLL] | None:
    global _PAM_LIBS
    with _PAM_LIBS_LOCK:
        if _PAM_LIBS is not None:
            return _PAM_LIBS
        c_name = ctypes.util.find_library("c")
        pam_name = ctypes.util.find_library("pam")
        if not c_name or not pam_name:
            return None
        libc = ctypes.CDLL(c_name, use_errno=True)
        libpam = ctypes.CDLL(pam_name, use_errno=True)
        libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
        libc.calloc.restype = ctypes.c_void_p
        libc.strdup.argtypes = [ctypes.c_char_p]
        libc.strdup.restype = ctypes.c_void_p

        pam_handle = ctypes.c_void_p
        libpam.pam_start.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.POINTER(_PamConv),
            ctypes.POINTER(pam_handle),
        ]
        libpam.pam_start.restype = ctypes.c_int
        libpam.pam_authenticate.argtypes = [pam_handle, ctypes.c_int]
        libpam.pam_authenticate.restype = ctypes.c_int
        libpam.pam_end.argtypes = [pam_handle, ctypes.c_int]
        libpam.pam_end.restype = ctypes.c_int

        _PAM_LIBS = (libc, libpam)
        return _PAM_LIBS


def verify_pam_password(username: str, password: str) -> tuple[bool, str | None]:
    if not SYS_USERNAME_RE.fullmatch(username):
        return False, "服务器用户名格式无效"
    if not password:
        return False, "服务器密码不能为空"
    libs = _get_pam_libs()
    if libs is None:
        return False, "当前系统不支持 PAM 密码校验，请在启动时使用 --server-password 指定服务器登录密码"
    libc, libpam = libs
    pw_bytes = password.encode("utf-8")

    def conv_cb(n_msg, msg_ptr, resp_ptr, app_data):
        if n_msg <= 0:
            return 19  # PAM_CONV_ERR
        arr_addr = libc.calloc(n_msg, ctypes.sizeof(_PamResponse))
        if not arr_addr:
            return 5  # PAM_BUF_ERR
        resp_array = ctypes.cast(arr_addr, ctypes.POINTER(_PamResponse))
        for i in range(n_msg):
            style = msg_ptr[i].contents.msg_style
            if style in (1, 2):  # PAM_PROMPT_ECHO_OFF / PAM_PROMPT_ECHO_ON
                dup = libc.strdup(pw_bytes)
                if not dup:
                    return 5
                resp_array[i].resp = dup
                resp_array[i].resp_retcode = 0
        resp_ptr[0] = resp_array
        return 0

    cb_ref = _CONV_FUNC(conv_cb)
    conv = _PamConv(cb_ref, None)
    handle = ctypes.c_void_p()

    service = b"sshd" if Path("/etc/pam.d/sshd").exists() else b"login"
    rc = libpam.pam_start(service, username.encode("utf-8"), ctypes.byref(conv), ctypes.byref(handle))
    if rc != 0:
        return False, f"PAM 初始化失败（错误码 {rc}）"
    try:
        rc = libpam.pam_authenticate(handle, 0)
    finally:
        libpam.pam_end(handle, rc)

    if rc == 0:
        return True, None
    if os.geteuid() != 0 and username != getpass.getuser():
        return False, (
            f"服务器用户名或密码错误（提示：当前服务以非 root 用户 {getpass.getuser()} 运行，"
            "Linux PAM 通常仅允许校验当前用户密码，或请用 sudo/root 启动）"
        )
    return False, "服务器用户名或密码错误"


class RateLimiter:
    def __init__(self, max_attempts: int = 5, window_seconds: int = 60, lockout_seconds: int = 30) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    def check(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(key, 0.0)
            if until > now:
                return False, max(1, int(until - now) + 1)
            return True, 0

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            items = [t for t in self._failures.get(key, []) if t > cutoff]
            items.append(now)
            self._failures[key] = items
            if len(items) >= self.max_attempts:
                self._locked_until[key] = now + self.lockout_seconds
                self._failures[key] = []

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


class RegisterIpStore:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "register_ips.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _load(self) -> dict[str, int]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}

    def _save(self, counts: dict[str, int]) -> None:
        temp = self.path.with_suffix(".tmp." + uuid.uuid4().hex[:8])
        temp.write_text(json.dumps(counts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.chmod(0o600)
        temp.replace(self.path)

    def consume(self, client_ip: str, limit: int) -> tuple[bool, int]:
        if limit <= 0:
            return True, 0
        key = (client_ip or "unknown").strip() or "unknown"
        with self._lock:
            counts = self._load()
            current = counts.get(key, 0)
            if current >= limit:
                return False, current
            new_count = current + 1
            counts[key] = new_count
            self._save(counts)
            return True, new_count


class UserStore:
    def __init__(self, data_dir: Path) -> None:
        self.users_path = data_dir / "users.json"
        self.users_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _load(self) -> dict[str, dict]:
        if not self.users_path.exists():
            return {}
        try:
            data = json.loads(self.users_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, users: dict[str, dict]) -> None:
        temp = self.users_path.with_suffix(".tmp." + uuid.uuid4().hex[:8])
        temp.write_text(json.dumps(users, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.chmod(0o600)
        temp.replace(self.users_path)

    @staticmethod
    def _hash_password(password: str, salt: bytes) -> str:
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
        return dk.hex()

    def has_users(self) -> bool:
        with self._lock:
            return bool(self._load())

    def register(self, username: str, password: str) -> dict:
        cleaned = username.strip()
        if not WEB_USERNAME_RE.fullmatch(cleaned) or cleaned.startswith("_"):
            raise ValueError("账号名需为 2-32 位字母、数字、点、下划线或短横线，且以字母或数字开头")
        if len(password) < 4 or len(password) > 128:
            raise ValueError("密码长度需在 4-128 位之间")
        with self._lock:
            users = self._load()
            key = cleaned.lower()
            if key in users:
                raise ValueError(f"账号已存在：{cleaned}")
            salt = os.urandom(16)
            record = {
                "username": cleaned,
                "salt": salt.hex(),
                "password_hash": self._hash_password(password, salt),
                "created_at": int(time.time()),
            }
            users[key] = record
            self._save(users)
            return {"username": cleaned, "created_at": record["created_at"]}

    def authenticate(self, username: str, password: str) -> dict | None:
        cleaned = username.strip()
        if not cleaned or not password:
            return None
        with self._lock:
            users = self._load()
            record = users.get(cleaned.lower())
            if not record:
                return None
            try:
                salt = bytes.fromhex(record["salt"])
                expected = record["password_hash"]
            except (KeyError, ValueError):
                return None
            actual = self._hash_password(password, salt)
            if not hmac.compare_digest(actual, expected):
                return None
            return {"username": record["username"], "created_at": record.get("created_at")}


@dataclass
class AuthManager:
    data_dir: Path
    auth_mode: str = "accounts"  # accounts | token | none
    bearer_token: str | None = None
    allowed_server_users: list[str] | None = None
    server_password: str | None = None
    server_verifier: object | None = None  # optional callable(username, password) -> (bool, str|None)
    max_register_per_ip: int = 3
    server_ttl_seconds: int = 24 * 3600
    user_ttl_seconds: int = 7 * 24 * 3600

    def __post_init__(self) -> None:
        self.secret = _load_or_create_secret(self.data_dir)
        self.users = UserStore(self.data_dir)
        self.register_ips = RegisterIpStore(self.data_dir)
        self.limiter = RateLimiter()

    def consume_register_quota(self, client_ip: str) -> tuple[bool, int]:
        return self.register_ips.consume(client_ip, self.max_register_per_ip)

    def verify_server_credentials(self, username: str, password: str, client_ip: str) -> tuple[bool, str | None, int]:
        allowed, retry_after = self.limiter.check(f"srv:{client_ip}")
        if not allowed:
            return False, f"尝试次数过多，请 {retry_after} 秒后再试", 429

        cleaned_user = (username or "").strip()
        if not cleaned_user:
            return False, "请输入服务器用户名", 400
        if self.allowed_server_users and cleaned_user not in self.allowed_server_users:
            self.limiter.record_failure(f"srv:{client_ip}")
            return False, "该服务器用户名未被允许登录网页", 401

        if self.server_verifier is not None:
            ok, err = self.server_verifier(cleaned_user, password)
        elif self.server_password is not None:
            ok = hmac.compare_digest(password, self.server_password)
            err = None if ok else "服务器用户名或密码错误"
        else:
            ok, err = verify_pam_password(cleaned_user, password)

        if not ok:
            self.limiter.record_failure(f"srv:{client_ip}")
            return False, err or "服务器用户名或密码错误", 401

        self.limiter.reset(f"srv:{client_ip}")
        return True, None, 200

    def issue_server_cookie_token(self, server_user: str) -> str:
        return sign_token(self.secret, {"kind": "server", "sub": server_user}, self.server_ttl_seconds)

    def verify_server_cookie_token(self, token: str | None) -> str | None:
        payload = verify_token(self.secret, token, "server")
        return str(payload["sub"]) if payload and payload.get("sub") else None

    def issue_user_cookie_token(self, username: str) -> str:
        return sign_token(self.secret, {"kind": "user", "sub": username}, self.user_ttl_seconds)

    def verify_user_cookie_token(self, token: str | None) -> str | None:
        payload = verify_token(self.secret, token, "user")
        return str(payload["sub"]) if payload and payload.get("sub") else None
