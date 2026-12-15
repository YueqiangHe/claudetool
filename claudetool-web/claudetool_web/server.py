from __future__ import annotations

import argparse
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import sys
import time
from urllib.parse import parse_qs, unquote, urlparse

from claudetool_web.runner import (
    PERMISSION_MODES,
    ClaudeRunner,
    SessionStore,
    WebConfig,
)


MAX_REQUEST_BYTES = 2 * 1024 * 1024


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
        cors_origin: str | None = None,
    ) -> None:
        self.config = config
        self.store = SessionStore(config.data_dir, config.default_cwd)
        self.runner = ClaudeRunner(config, self.store)
        self.auth_token = auth_token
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

    def log_message(self, format: str, *args: object) -> None:
        # Keep stderr clean in tests or quiet runs unless verbose logging is added later
        return

    @property
    def ctx(self) -> WebAppContext:
        return self.server.context

    def _add_common_headers(self) -> None:
        origin = self.ctx.cors_origin
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-API-Key")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")

    def _send_json(self, status: int, payload: object) -> None:
        body = _json_dumps(payload)
        self.send_response(status)
        self._add_common_headers()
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

    def _is_authorized(self, query: dict[str, list[str]]) -> bool:
        expected = self.ctx.auth_token
        if not expected:
            return True
        candidate = ""
        auth_header = self.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            candidate = auth_header[7:].strip()
        elif self.headers.get("X-API-Key"):
            candidate = self.headers.get("X-API-Key", "").strip()
        elif "token" in query and query["token"]:
            candidate = query["token"][0].strip()
        if not candidate:
            return False
        return hmac.compare_digest(candidate, expected)

    def _require_auth(self, query: dict[str, list[str]]) -> bool:
        if self._is_authorized(query):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "未授权：请提供有效的访问 Token"})
        return False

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

        if path == "/api/health":
            probe = self.ctx.runner.inspect_claude()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "auth_required": bool(self.ctx.auth_token),
                    "claude_available": bool(probe.get("available")),
                    "claude_version": probe.get("version"),
                    "default_cwd": str(self.ctx.config.default_cwd),
                },
            )
            return

        if not self._require_auth(query):
            return

        if path == "/api/config":
            probe = self.ctx.runner.inspect_claude()
            self._send_json(
                HTTPStatus.OK,
                {
                    "default_cwd": str(self.ctx.config.default_cwd),
                    "workspace_roots": [str(p) for p in self.ctx.config.workspace_roots],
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
                    "default_cwd": str(self.ctx.config.default_cwd),
                    "workspace_roots": [str(p) for p in self.ctx.config.workspace_roots],
                    "allow_any_cwd": self.ctx.config.allow_any_cwd,
                    "workspaces": self.ctx.config.list_workspaces(),
                },
            )
            return

        if path == "/api/sessions":
            sessions = self.ctx.store.list_sessions()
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
                session = self.ctx.store.get_session(rest)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if session is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
                return
            session["is_running"] = self.ctx.runner.is_running(rest)
            self._send_json(HTTPStatus.OK, {"session": session})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if not self._require_auth(query):
            return

        try:
            body = self._read_json_body()
        except OverflowError as exc:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/sessions":
            try:
                cwd = self.ctx.config.resolve_cwd(body.get("cwd"))
                session = self.ctx.store.create_session(
                    cwd=cwd,
                    title=body.get("title"),
                    model=body.get("model"),
                    permission_mode=body.get("permission_mode"),
                    system_prompt=body.get("system_prompt"),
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
            self._handle_direct_chat(body)
            return

        if path == "/v1/chat/completions":
            self._handle_openai_chat(body)
            return

        if path.startswith("/api/sessions/"):
            parts = [unquote(p) for p in path[len("/api/sessions/"):].strip("/").split("/") if p]
            if len(parts) == 2 and parts[1] == "chat":
                self._handle_session_chat(parts[0], body)
                return
            if len(parts) == 2 and parts[1] == "stop":
                try:
                    if self.ctx.store.get_session(parts[0]) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
                        return
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                stopped = self.ctx.runner.stop_session(parts[0])
                self._send_json(HTTPStatus.OK, {"stopped": stopped, "session_id": parts[0]})
                return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not self._require_auth(query):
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
        if self.ctx.runner.is_running(session_id):
            self._send_json(HTTPStatus.CONFLICT, {"error": "会话正在运行中，请先停止再修改"})
            return
        try:
            new_cwd = self.ctx.config.resolve_cwd(body["cwd"]) if "cwd" in body else None
            updated = self.ctx.store.update_session(
                session_id,
                title=body.get("title") if "title" in body else None,
                cwd=new_cwd,
                model=body.get("model") if "model" in body else None,
                permission_mode=body.get("permission_mode") if "permission_mode" in body else None,
                system_prompt=body.get("system_prompt") if "system_prompt" in body else None,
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
        if not self._require_auth(query):
            return
        if not path.startswith("/api/sessions/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return
        session_id = unquote(path[len("/api/sessions/"):]).strip("/")
        if not session_id or "/" in session_id:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
            return
        if self.ctx.runner.is_running(session_id):
            if query.get("force") == ["1"]:
                self.ctx.runner.stop_session(session_id)
            else:
                self._send_json(HTTPStatus.CONFLICT, {"error": "会话正在运行中，请先停止再删除"})
                return
        try:
            deleted = self.ctx.store.delete_session(session_id)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if not deleted:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "会话不存在"})
            return
        self._send_json(HTTPStatus.OK, {"deleted": True, "session_id": session_id})

    def _handle_direct_chat(self, body: dict) -> None:
        session_id = body.get("session_id")
        if session_id:
            self._handle_session_chat(str(session_id), body, default_stream=False)
            return
        try:
            cwd = self.ctx.config.resolve_cwd(body.get("cwd"))
            session = self.ctx.store.create_session(
                cwd=cwd,
                title=body.get("title"),
                model=body.get("model"),
                permission_mode=body.get("permission_mode"),
                system_prompt=body.get("system_prompt"),
            )
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._handle_session_chat(session["id"], body, default_stream=False)

    def _handle_session_chat(
        self,
        session_id: str,
        body: dict,
        *,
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

    def _handle_openai_chat(self, body: dict) -> None:
        try:
            prompt, system_prompt = _extract_openai_prompt(body.get("messages"))
            cwd = self.ctx.config.resolve_cwd(body.get("cwd"))
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": {"message": str(exc)}})
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": str(exc)}})
            return

        session_id = body.get("session_id")
        if session_id:
            try:
                if self.ctx.store.get_session(str(session_id)) is None:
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
            )
            session_id = session["id"]

        stream = bool(body.get("stream", False))
        model_label = body.get("model") or self.ctx.config.default_model or "claude-code"

        try:
            events = self.ctx.runner.start_run(
                str(session_id),
                prompt,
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="claudetool-web",
        description="在服务器上启动 Claude Code 网页 UI 与 HTTP/SSE API 服务（零外部依赖）。",
        epilog="传给 Claude Code 的额外参数可放在 -- 后，例如：claudetool-web -- --dangerously-skip-permissions",
    )
    p.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    p.add_argument("--port", type=int, default=8765, help="监听端口，默认 8765")
    p.add_argument("--token", default=os.environ.get("CLAUDETOOL_WEB_TOKEN"), help="可选：设置访问密码/Token（默认免密直连）")
    p.add_argument("--random-token", action="store_true", help="启动时自动生成随机访问 Token")
    p.add_argument("--no-auth", action="store_true", help="强制关闭 Token 认证（可覆盖环境变量）")
    p.add_argument(
        "--claude-command",
        default=os.environ.get("CLAUDETOOL_CLAUDE_COMMAND", "claude"),
        help="服务器上的 Claude Code 启动命令，默认 claude",
    )
    p.add_argument("--cwd", type=Path, default=Path.cwd(), help="默认工作目录，默认当前目录")
    p.add_argument("--workspace-root", action="append", type=Path, default=[], help="允许切换的工作区根目录（可重复）")
    p.add_argument("--allow-any-cwd", action="store_true", help="允许切换到服务器任意目录")
    p.add_argument(
        "--data-dir",
        type=Path,
        default=Path("~/.cache/claudetool/web"),
        help="会话数据持久化目录，默认 ~/.cache/claudetool/web",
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
        default_model=args.model,
        default_permission_mode=args.permission_mode,
        allowed_tools=allowed,
        max_turns=args.max_turns,
        use_login_shell=args.login_shell,
        extra_args=list(extra_args or []),
    )
    token: str | None
    if args.no_auth:
        token = None
    elif args.token:
        token = args.token
    elif getattr(args, "random_token", False):
        token = secrets.token_urlsafe(24)
    else:
        token = None

    context = WebAppContext(config, auth_token=token, cors_origin=args.cors_origin)
    server = ClaudeHTTPServer((args.host, args.port), context)
    return server, token


def _detect_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        return None
    return None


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
    say(f"默认工作目录：{server.context.config.default_cwd}")
    if probe.get("available"):
        say(f"Claude Code 就绪：{probe.get('version') or probe.get('command')}")
    else:
        say(f"警告：暂未检测到 '{server.context.config.claude_command}'，请确认服务器已安装并配置好 Claude Code")

    if bind_host in ("0.0.0.0", "::", ""):
        lan_ip = _detect_lan_ip()
        urls = [f"http://127.0.0.1:{bind_port}/"]
        if lan_ip:
            urls.insert(0, f"http://{lan_ip}:{bind_port}/")
    else:
        urls = [f"http://{bind_host}:{bind_port}/"]

    if token:
        say(f"访问 Token：{token}")
        for url in urls:
            say(f"快捷登录链接：{url}#token={token}")
    else:
        say("当前为免密直连模式，直接在浏览器打开以下网址即可使用：")
        for url in urls:
            say(f"  -> {url}")
        say("提示：如需设置访问密码，可在启动时加上 --token 你的密码")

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
