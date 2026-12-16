from __future__ import annotations

import argparse
from email.parser import BytesParser
from email.policy import default as email_default_policy
import getpass
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import json
import mimetypes
import os
from pathlib import Path
import queue
import secrets
import ssl
import sys
import time
from urllib.parse import parse_qs, quote, unquote, urlparse

from claudetool_web.auth import AuthManager
from claudetool_web.runner import (
    PERMISSION_MODES,
    ClaudeRunner,
    SessionStore,
    WebConfig,
)


MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
SERVER_COOKIE_NAME = "ct_srv"
USER_COOKIE_NAME = "ct_usr"


def say(message: str) -> None:
    print(f"[claudetool-web] {message}", file=sys.stderr, flush=True)


def load_index_html() -> bytes:
    static_file = Path(__file__).resolve().parent / "static" / "index.html"
    if static_file.is_file():
        return static_file.read_bytes()
    return resources.files("claudetool_web").joinpath("static/index.html").read_bytes()


class WebAppContext:
    def __init__(
        self,
        config: WebConfig,
        *,
        auth_token: str | None = None,
        auth_mode: str | None = None,
        allowed_server_users: list[str] | None = None,
        server_password: str | None = None,
        server_verifier: object | None = None,
        max_register_per_ip: int = 3,
        trust_proxy: bool = False,
        cors_origin: str | None = None,
    ) -> None:
        self.config = config
        self.store = SessionStore(config.data_dir, config.default_cwd)
        self.runner = ClaudeRunner(config, self.store)
        if auth_mode is None:
            resolved_mode = "token" if auth_token else "accounts"
        else:
            resolved_mode = auth_mode
        self.auth_token = auth_token
        self.trust_proxy = trust_proxy
        self.auth = AuthManager(
            config.data_dir,
            auth_mode=resolved_mode,
            bearer_token=auth_token,
            allowed_server_users=allowed_server_users,
            server_password=server_password,
            server_verifier=server_verifier,
            max_register_per_ip=max_register_per_ip,
        )
        self.cors_origin = cors_origin
        self.index_html = load_index_html()


def _json_dumps(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")


def _extract_openai_prompt(messages: object) -> tuple[str, str | None]:
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages 必须是非空数组")
    system_parts: list[str] = []
    conversation_parts: list[str] = []
    last_user: str | None = None
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if isinstance(content, list):
            text = "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        elif isinstance(content, str):
            text = content
        else:
            text = ""
        if role == "system" and text:
            system_parts.append(text)
        elif role == "user" and text:
            last_user = text
            conversation_parts.append(f"User: {text}")
        elif role == "assistant" and text:
            conversation_parts.append(f"Assistant: {text}")
    if last_user is None:
        raise ValueError("messages 中至少需要一条 user 消息")
    if len(conversation_parts) <= 1:
        prompt = last_user
    else:
        prompt = "\n\n".join(conversation_parts)
    system_prompt = "\n\n".join(system_parts) if system_parts else None
    return prompt, system_prompt


class ClaudeWebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ClaudeHTTPServer

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(30.0)
        except OSError:
            pass

    def log_message(self, format: str, *args: object) -> None:
        return

    @property
    def ctx(self) -> WebAppContext:
        return self.server.context

    def _client_ip(self) -> str:
        peer = str(self.client_address[0]) if self.client_address else "unknown"
        if self.ctx.trust_proxy or peer in ("127.0.0.1", "::1"):
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            if forwarded:
                return forwarded
        return peer

    def _cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return {}
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return {}
        return {k: m.value for k, m in jar.items()}

    def _cookie_header(self, name: str, value: str, *, max_age: int) -> str:
        parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        return "; ".join(parts)

    def _add_common_headers(self) -> None:
        origin = self.ctx.cors_origin
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Credentials", "true")

    def _send_json(
        self,
        status: int,
        payload: object,
        *,
        cookies: list[str] | None = None,
    ) -> None:
        body = _json_dumps(payload)
        self.send_response(status)
        self._add_common_headers()
        if cookies:
            for c in cookies:
                self.send_header("Set-Cookie", c)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, content: bytes) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _read_json_body(self) -> dict:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("无效的 Content-Length") from exc
        if length < 0 or length > MAX_REQUEST_BYTES:
            raise OverflowError("请求体过大")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise ValueError("请求体必须是合法 JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return parsed

    def _token_from_request(self, query: dict[str, list[str]]) -> str:
        auth_header = self.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        if self.headers.get("X-API-Key"):
            return self.headers.get("X-API-Key", "").strip()
        if "token" in query and query["token"]:
            return query["token"][0].strip()
        return ""

    def _auth_state(self) -> dict[str, object]:
        mode = self.ctx.auth.auth_mode
        if mode == "none":
            return {
                "auth_mode": "none",
                "server_verified": True,
                "server_user": None,
                "logged_in": True,
                "username": None,
                "has_users": False,
                "default_server_user": getpass.getuser(),
            }
        if mode == "token":
            return {
                "auth_mode": "token",
                "server_verified": True,
                "server_user": None,
                "logged_in": False,
                "username": None,
                "has_users": False,
                "default_server_user": getpass.getuser(),
            }
        cookies = self._cookies()
        srv_user = self.ctx.auth.verify_server_cookie_token(cookies.get(SERVER_COOKIE_NAME))
        web_user = self.ctx.auth.verify_user_cookie_token(cookies.get(USER_COOKIE_NAME))
        return {
            "auth_mode": "accounts",
            "server_verified": bool(srv_user),
            "server_user": srv_user,
            "logged_in": bool(srv_user and web_user),
            "username": web_user if srv_user else None,
            "has_users": self.ctx.auth.users.has_users(),
            "default_server_user": getpass.getuser(),
        }

    def _resolve_owner(self, query: dict[str, list[str]]) -> str | None:
        mode = self.ctx.auth.auth_mode
        if mode == "none":
            return "_default"
        if mode == "token":
            expected = self.ctx.auth_token or ""
            candidate = self._token_from_request(query)
            if expected and candidate and hmac.compare_digest(candidate, expected):
                return "_default"
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "未授权：请提供有效的访问 Token"})
            return None

        # mode == "accounts"
        cookies = self._cookies()
        srv_user = self.ctx.auth.verify_server_cookie_token(cookies.get(SERVER_COOKIE_NAME))
        web_user = self.ctx.auth.verify_user_cookie_token(cookies.get(USER_COOKIE_NAME))
        if srv_user and web_user:
            return web_user
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {
                "error": "请先登录服务器并登录个人账号",
                "server_verified": bool(srv_user),
                "logged_in": False,
            },
        )
        return None

    def _wants_stream(self, body: dict, *, default: bool) -> bool:
        if "stream" in body and body["stream"] is not None:
            return bool(body["stream"])
        accept = self.headers.get("Accept", "")
        if "text/event-stream" in accept:
            return True
        return default

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._add_common_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send_html(self.ctx.index_html)
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/api/health":
            probe = self.ctx.runner.inspect_claude()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "auth_mode": self.ctx.auth.auth_mode,
                    "auth_required": self.ctx.auth.auth_mode != "none",
                    "claude_available": bool(probe.get("available")),
                    "claude_version": probe.get("version"),
                    "default_cwd": str(self.ctx.config.default_cwd),
                },
            )
            return

        if path == "/api/auth/status":
            self._send_json(HTTPStatus.OK, self._auth_state())
            return

        owner = self._resolve_owner(query)
        if owner is None:
            return

        if path == "/api/config":
            probe = self.ctx.runner.inspect_claude()
            self._send_json(
                HTTPStatus.OK,
                {
                    "auth": self._auth_state(),
                    "default_cwd": str(self.ctx.config.default_cwd_for(owner)),
                    "workspace_roots": [str(p) for p in self.ctx.config.workspace_roots_for(owner)],
                    "allow_any_cwd": self.ctx.config.allow_any_cwd,
                    "default_model": self.ctx.config.default_model,
                    "default_permission_mode": self.ctx.config.default_permission_mode,
                    "permission_modes": list(PERMISSION_MODES),
                    "active_sessions": self.ctx.runner.active_session_ids(),
                    "claude": probe,
                },
            )
            return

        if path == "/api/workspaces":
            self._send_json(
                HTTPStatus.OK,
                {
                    "default_cwd": str(self.ctx.config.default_cwd_for(owner)),
                    "workspace_roots": [str(p) for p in self.ctx.config.workspace_roots_for(owner)],
                    "allow_any_cwd": self.ctx.config.allow_any_cwd,
                    "workspaces": self.ctx.config.list_workspaces(owner=owner),
                },
            )
            return

        if path == "/api/files":
            raw_cwd = query.get("cwd", [None])[0]
            try:
                cwd = self.ctx.config.resolve_cwd(raw_cwd, owner=owner)
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            files = self.ctx.config.list_workspace_files(cwd)
            self._send_json(HTTPStatus.OK, {"cwd": str(cwd), "files": files})
            return

        if path == "/api/files/download":
            self._handle_file_download(query, owner=owner)
            return

        if path == "/api/sessions":
            sessions = self.ctx.store.list_sessions(owner=owner)
            active = set(self.ctx.runner.active_session_ids())
            for item in sessions:
                item["is_running"] = item["id"] in active
            self._send_json(HTTPStatus.OK, {"sessions": sessions})
            return

        if path.startswith("/api/sessions/"):
            rest = unquote(path[len("/api/sessions/"):]).strip("/")
            if not rest or "/" in rest:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return
            try:
                session = self.ctx.store.get_session(rest, owner=owner)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if session is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
                return
            if not self.ctx.config.custom_cwd and not self.ctx.config.explicit_roots and not self.ctx.config.allow_any_cwd:
                try:
                    self.ctx.config.resolve_cwd(session.get("cwd"), owner=owner)
                except (ValueError, PermissionError):
                    session["cwd"] = str(self.ctx.config.default_cwd_for(owner))
                    self.ctx.store.save_session(session)
            session["is_running"] = self.ctx.runner.is_running(rest)
            self._send_json(HTTPStatus.OK, {"session": session})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/files/upload":
            owner = self._resolve_owner(query)
            if owner is None:
                self.close_connection = True
                return
            self._handle_file_upload(query, owner=owner)
            return

        try:
            body = self._read_json_body()
        except OverflowError as exc:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/auth/server-login":
            self._handle_server_login(body)
            return
        if path == "/api/auth/register":
            self._handle_user_register(body)
            return
        if path == "/api/auth/login":
            self._handle_user_login(body)
            return
        if path == "/api/auth/logout":
            self._handle_logout(body)
            return

        owner = self._resolve_owner(query)
        if owner is None:
            return

        if path == "/api/workspaces":
            name = body.get("name")
            if not isinstance(name, str):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请提供目录名称 name"})
                return
            try:
                created = self.ctx.config.create_workspace(name, owner=owner)
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(
                HTTPStatus.CREATED,
                {"workspace": {"path": str(created), "name": created.name, "kind": "project"}},
            )
            return

        if path == "/api/sessions":
            try:
                cwd = self.ctx.config.resolve_cwd(body.get("cwd"), owner=owner)
                session = self.ctx.store.create_session(
                    cwd=cwd,
                    title=body.get("title"),
                    model=body.get("model"),
                    permission_mode=body.get("permission_mode"),
                    system_prompt=body.get("system_prompt"),
                    owner=owner,
                )
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            session["is_running"] = False
            self._send_json(HTTPStatus.CREATED, {"session": session})
            return

        if path == "/api/chat":
            self._handle_direct_chat(body, owner=owner)
            return

        if path == "/v1/chat/completions":
            self._handle_openai_chat(body, owner=owner)
            return

        if path.startswith("/api/sessions/"):
            parts = [unquote(p) for p in path[len("/api/sessions/"):].strip("/").split("/") if p]
            if len(parts) == 2 and parts[1] == "chat":
                self._handle_session_chat(parts[0], body, owner=owner)
                return
            if len(parts) == 2 and parts[1] == "stop":
                try:
                    if self.ctx.store.get_session(parts[0], owner=owner) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
                        return
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                stopped = self.ctx.runner.stop_session(parts[0])
                self._send_json(HTTPStatus.OK, {"stopped": stopped, "session_id": parts[0]})
                return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})

    def _handle_server_login(self, body: dict) -> None:
        if self.ctx.auth.auth_mode != "accounts":
            self._send_json(HTTPStatus.OK, {"ok": True, "auth_mode": self.ctx.auth.auth_mode})
            return
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请提供服务器用户名和密码"})
            return
        ok, err, status = self.ctx.auth.verify_server_credentials(username, password, self._client_ip())
        if not ok:
            self._send_json(status, {"error": err or "服务器登录失败"})
            return
        cleaned = username.strip()
        tok = self.ctx.auth.issue_server_cookie_token(cleaned)
        cookie = self._cookie_header(SERVER_COOKIE_NAME, tok, max_age=self.ctx.auth.server_ttl_seconds)
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "server_user": cleaned,
                "has_users": self.ctx.auth.users.has_users(),
            },
            cookies=[cookie],
        )

    def _require_server_gate(self) -> str | None:
        cookies = self._cookies()
        srv_user = self.ctx.auth.verify_server_cookie_token(cookies.get(SERVER_COOKIE_NAME))
        if not srv_user:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "请先验证服务器账号密码"})
            return None
        return srv_user

    def _handle_user_register(self, body: dict) -> None:
        if self.ctx.auth.auth_mode != "accounts":
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "当前模式不支持账号注册"})
            return
        if not self._require_server_gate():
            return
        allowed, _ = self.ctx.auth.consume_register_quota(self._client_ip())
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": f"同一 IP 的注册请求不能超过 {self.ctx.auth.max_register_per_ip} 个"},
            )
            return
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请提供账号名和密码"})
            return
        try:
            user = self.ctx.auth.users.register(username, password)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        tok = self.ctx.auth.issue_user_cookie_token(user["username"])
        cookie = self._cookie_header(USER_COOKIE_NAME, tok, max_age=self.ctx.auth.user_ttl_seconds)
        self._send_json(
            HTTPStatus.CREATED,
            {"ok": True, "username": user["username"]},
            cookies=[cookie],
        )

    def _handle_user_login(self, body: dict) -> None:
        if self.ctx.auth.auth_mode != "accounts":
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "当前模式不支持账号登录"})
            return
        if not self._require_server_gate():
            return
        client_key = f"usr:{self._client_ip()}"
        allowed, retry_after = self.ctx.auth.limiter.check(client_key)
        if not allowed:
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": f"尝试次数过多，请 {retry_after} 秒后再试"})
            return
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请提供账号名和密码"})
            return
        user = self.ctx.auth.users.authenticate(username, password)
        if not user:
            self.ctx.auth.limiter.record_failure(client_key)
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "账号或密码错误"})
            return
        self.ctx.auth.limiter.reset(client_key)
        tok = self.ctx.auth.issue_user_cookie_token(user["username"])
        cookie = self._cookie_header(USER_COOKIE_NAME, tok, max_age=self.ctx.auth.user_ttl_seconds)
        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "username": user["username"]},
            cookies=[cookie],
        )

    def _handle_logout(self, body: dict) -> None:
        cookies = [self._cookie_header(USER_COOKIE_NAME, "", max_age=0)]
        if body.get("full"):
            cookies.append(self._cookie_header(SERVER_COOKIE_NAME, "", max_age=0))
        self._send_json(HTTPStatus.OK, {"ok": True}, cookies=cookies)

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        owner = self._resolve_owner(query)
        if owner is None:
            return
        if path == "/api/files":
            raw_cwd = query.get("cwd", [None])[0]
            rel_path = query.get("path", [""])[0]
            try:
                cwd = self.ctx.config.resolve_cwd(raw_cwd, owner=owner)
                deleted = self.ctx.config.delete_workspace_file(cwd, rel_path)
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
                return
            self._send_json(HTTPStatus.OK, {"deleted": True, "path": rel_path})
            return
        if not path.startswith("/api/sessions/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return
        session_id = unquote(path[len("/api/sessions/"):]).strip("/")
        if not session_id or "/" in session_id:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return
        try:
            body = self._read_json_body()
        except OverflowError as exc:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if self.ctx.store.get_session(session_id, owner=owner) is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
            return
        if self.ctx.runner.is_running(session_id):
            self._send_json(HTTPStatus.CONFLICT, {"error": "会话正在运行中，请先停止再修改"})
            return
        try:
            new_cwd = self.ctx.config.resolve_cwd(body["cwd"], owner=owner) if "cwd" in body else None
            updated = self.ctx.store.update_session(
                session_id,
                title=body.get("title") if "title" in body else None,
                cwd=new_cwd,
                model=body.get("model") if "model" in body else None,
                permission_mode=body.get("permission_mode") if "permission_mode" in body else None,
                system_prompt=body.get("system_prompt") if "system_prompt" in body else None,
                owner=owner,
            )
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if updated is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
            return
        updated["is_running"] = False
        self._send_json(HTTPStatus.OK, {"session": updated})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        owner = self._resolve_owner(query)
        if owner is None:
            return
        if path == "/api/files":
            raw_cwd = query.get("cwd", [None])[0]
            rel_path = query.get("path", [""])[0]
            try:
                cwd = self.ctx.config.resolve_cwd(raw_cwd, owner=owner)
                deleted = self.ctx.config.delete_workspace_file(cwd, rel_path)
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if not deleted:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
                return
            self._send_json(HTTPStatus.OK, {"deleted": True, "path": rel_path})
            return
        if not path.startswith("/api/sessions/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return
        session_id = unquote(path[len("/api/sessions/"):]).strip("/")
        if not session_id or "/" in session_id:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return
        try:
            existing = self.ctx.store.get_session(session_id, owner=owner)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if existing is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
            return
        if self.ctx.runner.is_running(session_id):
            if query.get("force") == ["1"]:
                self.ctx.runner.stop_session(session_id)
            else:
                self._send_json(HTTPStatus.CONFLICT, {"error": "会话正在运行中，请先停止再删除"})
                return
        deleted = self.ctx.store.delete_session(session_id, owner=owner)
        if not deleted:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
            return
        self._send_json(HTTPStatus.OK, {"deleted": True, "session_id": session_id})

    def _handle_file_download(self, query: dict[str, list[str]], *, owner: str) -> None:
        raw_cwd = query.get("cwd", [None])[0]
        rel_path = query.get("path", [""])[0]
        try:
            cwd = self.ctx.config.resolve_cwd(raw_cwd, owner=owner)
            target, rel = self.ctx.config.safe_workspace_target(cwd, rel_path)
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"文件不存在：{rel}"})
            return
        data = target.read_bytes()
        ctype, _ = mimetypes.guess_type(target.name)
        self.send_response(HTTPStatus.OK)
        self._add_common_headers()
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        encoded_name = quote(target.name)
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded_name}")
        self.end_headers()
        self.wfile.write(data)

    def _handle_file_upload(self, query: dict[str, list[str]], *, owner: str) -> None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 Content-Length 请求头"})
            return
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的 Content-Length"})
            return
        if length < 0 or length > MAX_UPLOAD_BYTES:
            self.close_connection = True
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": f"上传内容过大（最大支持 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB）"},
            )
            return
        raw_body = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")

        raw_cwd = query.get("cwd", [None])[0]
        overwrite = query.get("overwrite", ["true"])[0].lower() != "false"
        uploaded_items: list[tuple[str, bytes]] = []

        if "multipart/form-data" in content_type.lower():
            header_block = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="replace")
            msg = BytesParser(policy=email_default_policy).parsebytes(header_block + raw_body)
            if not msg.is_multipart():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无法解析 multipart/form-data 上传内容"})
                return
            rel_overrides: list[str] = []
            for part in msg.iter_parts():
                field_name = part.get_param("name", header="content-disposition")
                filename = part.get_filename()
                if filename is None:
                    val = part.get_content() if part.get_content_maintype() == "text" else (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
                    if field_name == "cwd" and val.strip():
                        raw_cwd = val.strip()
                    elif field_name == "overwrite":
                        overwrite = val.strip().lower() != "false"
                    elif field_name == "relative_path" and val.strip():
                        rel_overrides.append(val.strip())
                else:
                    payload = part.get_payload(decode=True)
                    if payload is None:
                        payload = b""
                    uploaded_items.append((filename, payload))
            if len(rel_overrides) == len(uploaded_items) and uploaded_items:
                uploaded_items = [(rel_overrides[i], uploaded_items[i][1]) for i in range(len(uploaded_items))]
        else:
            raw_name = self.headers.get("X-Filename") or query.get("filename", [""])[0]
            if not raw_name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请使用 multipart/form-data 上传，或提供 ?filename= 参数"})
                return
            uploaded_items.append((unquote(raw_name), raw_body))

        if not uploaded_items:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "未收到任何上传文件"})
            return

        try:
            cwd = self.ctx.config.resolve_cwd(raw_cwd, owner=owner)
            saved = [
                self.ctx.config.save_uploaded_file(cwd, name, data, overwrite=overwrite)
                for name, data in uploaded_items
            ]
        except FileExistsError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.CREATED, {"cwd": str(cwd), "files": saved})

    def _handle_direct_chat(self, body: dict, *, owner: str) -> None:
        session_id = body.get("session_id")
        if session_id:
            self._handle_session_chat(str(session_id), body, owner=owner, default_stream=False)
            return
        try:
            cwd = self.ctx.config.resolve_cwd(body.get("cwd"), owner=owner)
            session = self.ctx.store.create_session(
                cwd=cwd,
                title=body.get("title"),
                model=body.get("model"),
                permission_mode=body.get("permission_mode"),
                system_prompt=body.get("system_prompt"),
                owner=owner,
            )
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._handle_session_chat(session["id"], body, owner=owner, default_stream=False)

    def _handle_session_chat(
        self,
        session_id: str,
        body: dict,
        *,
        owner: str,
        default_stream: bool = True,
    ) -> None:
        prompt = body.get("prompt")
        if not isinstance(prompt, str):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少字符串字段 prompt"})
            return
        allowed_tools = body.get("allowed_tools")
        if allowed_tools is not None and not isinstance(allowed_tools, list):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "allowed_tools 必须是字符串列表"})
            return
        disallowed_tools = body.get("disallowed_tools")
        if disallowed_tools is not None and not isinstance(disallowed_tools, list):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "disallowed_tools 必须是字符串列表"})
            return
        max_turns = body.get("max_turns")
        if max_turns is not None:
            try:
                max_turns = int(max_turns)
            except (TypeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "max_turns 必须是整数"})
                return

        stream = self._wants_stream(body, default=default_stream)
        include_raw = bool(body.get("include_raw", False))

        try:
            events = self.ctx.runner.start_run(
                session_id,
                prompt,
                owner=owner,
                model=body.get("model"),
                permission_mode=body.get("permission_mode"),
                allowed_tools=allowed_tools,
                disallowed_tools=disallowed_tools,
                max_turns=max_turns,
                include_raw=include_raw,
            )
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            return
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except RuntimeError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
            return

        if stream:
            self._stream_sse(events)
            return

        done_payload: dict | None = None
        while True:
            item = events.get()
            if item is None:
                break
            ev_name, data = item
            if ev_name == "done":
                done_payload = data
        if done_payload is None:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "未收到完成事件"})
            return
        status = HTTPStatus.OK if not done_payload.get("is_error") else HTTPStatus.BAD_GATEWAY
        self._send_json(status, done_payload)

    def _stream_sse(self, events: queue.Queue[tuple[str, dict] | None]) -> None:
        try:
            self.connection.settimeout(None)
        except OSError:
            pass
        self.send_response(HTTPStatus.OK)
        self._add_common_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        try:
            while True:
                try:
                    item = events.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                ev_name, data = item
                payload = json.dumps(data, ensure_ascii=False)
                chunk = f"event: {ev_name}\ndata: {payload}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _handle_openai_chat(self, body: dict, *, owner: str) -> None:
        try:
            prompt, system_prompt = _extract_openai_prompt(body.get("messages"))
            cwd = self.ctx.config.resolve_cwd(body.get("cwd"), owner=owner)
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": {"message": str(exc)}})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": str(exc)}})
            return

        session_id = body.get("session_id")
        if session_id:
            try:
                if self.ctx.store.get_session(str(session_id), owner=owner) is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": "会话不存在"}})
                    return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": str(exc)}})
                return
        else:
            session = self.ctx.store.create_session(
                cwd=cwd,
                model=body.get("model"),
                system_prompt=system_prompt,
                owner=owner,
            )
            session_id = session["id"]

        stream = bool(body.get("stream", False))
        model_label = body.get("model") or self.ctx.config.default_model or "claude-code"

        try:
            events = self.ctx.runner.start_run(
                str(session_id),
                prompt,
                owner=owner,
                model=body.get("model"),
                permission_mode=body.get("permission_mode"),
            )
        except RuntimeError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": {"message": str(exc)}})
            return
        except (ValueError, PermissionError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": str(exc)}})
            return

        completion_id = f"chatcmpl-{int(time.time())}"
        created = int(time.time())

        if stream:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass
            self.send_response(HTTPStatus.OK)
            self._add_common_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True

            saw_deltas = False
            try:
                while True:
                    try:
                        item = events.get(timeout=15.0)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        break
                    ev_name, data = item
                    if ev_name == "delta" and data.get("kind") == "text":
                        saw_deltas = True
                        chunk = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_label,
                            "choices": [{"index": 0, "delta": {"content": data["text"]}, "finish_reason": None}],
                        }
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    elif ev_name == "message" and not saw_deltas and data.get("text"):
                        chunk = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_label,
                            "choices": [{"index": 0, "delta": {"content": data["text"]}, "finish_reason": None}],
                        }
                        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    elif ev_name == "done":
                        final_chunk = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_label,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                        self.wfile.write(f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            return

        done_payload: dict | None = None
        while True:
            item = events.get()
            if item is None:
                break
            if item[0] == "done":
                done_payload = item[1]
        if done_payload is None:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {"message": "未收到完成事件"}})
            return
        if done_payload.get("is_error"):
            self._send_json(
                HTTPStatus.BAD_GATEWAY,
                {"error": {"message": done_payload.get("error") or "Claude 执行失败"}},
            )
            return
        self._send_json(
            HTTPStatus.OK,
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model_label,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": done_payload.get("result", "")},
                        "finish_reason": "stop",
                    }
                ],
                "usage": done_payload.get("usage") or {},
                "claudetool": {
                    "session_id": session_id,
                    "claude_session_id": done_payload.get("claude_session_id"),
                    "cost_usd": done_payload.get("cost_usd"),
                    "duration_ms": done_payload.get("duration_ms"),
                },
            },
        )


class ClaudeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], context: WebAppContext) -> None:
        self.context = context
        super().__init__(server_address, ClaudeWebHandler)

    def handle_error(self, request: object, client_address: object) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError, ssl.SSLError)):
            return
        super().handle_error(request, client_address)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="claudetool-web",
        description="在服务器上启动 Claude Code 网页 UI 与 HTTP/SSE API 服务（零外部依赖）。",
        epilog="传给 Claude Code 的额外参数可放在 -- 后，例如：claudetool-web -- --dangerously-skip-permissions",
    )
    p.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    p.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    p.add_argument("--token", default=os.environ.get("CLAUDETOOL_WEB_TOKEN"), help="可选：使用固定 API Token 模式代替账号登录")
    p.add_argument("--random-token", action="store_true", help="启动时生成随机 API Token 并启用 Token 模式")
    p.add_argument("--no-auth", action="store_true", help="关闭所有认证（仅限受信内网或本地调试）")
    p.add_argument("--server-user", action="append", default=[], help="允许验证服务器登录的系统用户名，可重复，默认不限制")
    p.add_argument("--server-password", help="可选：自定义服务器登录密码（不传则通过 Linux PAM 校验真实系统密码）")
    p.add_argument("--max-register-per-ip", type=int, default=3, help="同一 IP 最多允许发起的注册请求数，默认 3")
    p.add_argument("--trust-proxy", action="store_true", help="信任反向代理传入的 X-Forwarded-For 请求头来识别客户端 IP")
    p.add_argument(
        "--claude-command",
        default=os.environ.get("CLAUDETOOL_CLAUDE_COMMAND", "claude"),
        help="服务器上的 Claude Code 启动命令，默认 claude",
    )
    p.add_argument("--cwd", type=Path, default=None, help="可选：自定义默认工作目录；不传则自动使用独立工作区（与工具源码隔离）")
    p.add_argument("--workspaces-dir", type=Path, default=None, help="可选：独立工作区根目录，默认 <data-dir>/workspaces")
    p.add_argument("--workspace-root", action="append", type=Path, default=[], help="允许切换的工作区根目录（可重复）")
    p.add_argument("--allow-any-cwd", action="store_true", help="允许切换到服务器任意目录")
    p.add_argument(
        "--data-dir",
        type=Path,
        default=Path("~/.cache/claudetool/web"),
        help="会话与账号数据持久化目录，默认 ~/.cache/claudetool/web",
    )
    p.add_argument("--model", help="默认模型名称（透传给 --model）")
    p.add_argument("--permission-mode", choices=PERMISSION_MODES, help="默认权限模式（透传给 --permission-mode）")
    p.add_argument("--allowed-tools", help="默认允许的工具列表，逗号分隔，例如 Read,Bash")
    p.add_argument("--max-turns", type=int, help="每次对话最大工具轮数")
    p.add_argument(
        "--login-shell",
        choices=("auto", "always", "never"),
        default="auto",
        help="是否通过 bash -lic 加载环境（默认 auto）",
    )
    p.add_argument("--cors-origin", help="允许跨域的 Origin，例如 * 或 https://example.com")
    return p


def create_server_from_args(args: argparse.Namespace, extra_args: list[str] | None = None) -> tuple[ClaudeHTTPServer, str | None]:
    if not 0 <= args.port <= 65535:
        raise ValueError("端口必须在 0–65535 之间")
    allowed = [t.strip() for t in (args.allowed_tools or "").split(",") if t.strip()]
    config = WebConfig(
        claude_command=args.claude_command,
        default_cwd=args.cwd,
        workspace_roots=args.workspace_root,
        allow_any_cwd=args.allow_any_cwd,
        data_dir=args.data_dir,
        workspaces_dir=getattr(args, "workspaces_dir", None),
        default_model=args.model,
        default_permission_mode=args.permission_mode,
        allowed_tools=allowed,
        max_turns=args.max_turns,
        use_login_shell=args.login_shell,
        extra_args=list(extra_args or []),
    )
    token: str | None = None
    if args.no_auth:
        auth_mode = "none"
    elif args.token:
        auth_mode = "token"
        token = args.token
    elif getattr(args, "random_token", False):
        auth_mode = "token"
        token = secrets.token_urlsafe(24)
    else:
        auth_mode = "accounts"

    context = WebAppContext(
        config,
        auth_token=token,
        auth_mode=auth_mode,
        allowed_server_users=list(getattr(args, "server_user", []) or []) or None,
        server_password=getattr(args, "server_password", None),
        max_register_per_ip=getattr(args, "max_register_per_ip", 3),
        trust_proxy=bool(getattr(args, "trust_proxy", False)),
        cors_origin=args.cors_origin,
    )
    server = ClaudeHTTPServer((args.host, args.port), context)
    return server, token


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--" in arguments:
        sep = arguments.index("--")
        own, forwarded = arguments[:sep], arguments[sep + 1:]
    else:
        own, forwarded = arguments, []

    args = build_parser().parse_args(own)
    try:
        server, token = create_server_from_args(args, forwarded)
    except (OSError, ValueError, RuntimeError) as exc:
        say(f"启动失败：{exc}")
        return 1

    probe = server.context.runner.inspect_claude()
    bind_host, bind_port = server.server_address[:2]
    say(f"服务已启动：监听 {bind_host}:{bind_port}")
    if server.context.config.custom_cwd:
        say(f"默认工作目录：{server.context.config.default_cwd}")
    elif server.context.auth.auth_mode == "accounts":
        say(f"独立工作区基目录：{server.context.config.workspaces_base}/<账号名>")
    else:
        say(f"独立工作区目录：{server.context.config.default_cwd}")
    if probe.get("available"):
        say(f"Claude Code 就绪：{probe.get('version') or probe.get('command')}")
    else:
        say(f"警告：暂未检测到 '{server.context.config.claude_command}'，请确认服务器已安装并配置好 Claude Code")

    if bind_host in ("0.0.0.0", "::", ""):
        urls = [f"http://<服务器IP>:{bind_port}/", f"http://127.0.0.1:{bind_port}/"]
    else:
        urls = [f"http://{bind_host}:{bind_port}/"]

    mode = server.context.auth.auth_mode
    if mode == "accounts":
        say("认证模式：服务器登录校验 + 网页个人账号（多用户会话隔离）")
        for url in urls:
            say(f"  -> {url}")
        say("打开网页后：第 1 步输入服务器账号密码（如 root），第 2 步注册或登录个人账号即可查看历史对话。")
    elif mode == "token" and token:
        say(f"访问 Token：{token}")
        for url in urls:
            say(f"快捷登录链接：{url}#token={token}")
    else:
        say("警告：已关闭所有认证（--no-auth），请勿直接暴露在公网！")
        for url in urls:
            say(f"  -> {url}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        say("正在关闭服务……")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
