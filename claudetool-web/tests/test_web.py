"""Integration tests for the self-hosted Web UI and HTTP/SSE API."""
from __future__ import annotations

import argparse
from http.cookiejar import CookieJar
import http.client
import json
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

from claudetool_web.auth import verify_pam_password
from claudetool_web.server import create_server_from_args


FAKE_CLAUDE_SCRIPT = r'''import json, os, pathlib, sys, time

args = sys.argv[1:]
if "--version" in args:
    print("2.0.99 (Fake Claude Code)")
    raise SystemExit(0)
if "--help" in args:
    print("Usage: claude [options]\n  --include-partial-messages\n  --append-system-prompt")
    raise SystemExit(0)

if "--" not in args:
    print("missing -- separator", file=sys.stderr)
    raise SystemExit(2)

sep = args.index("--")
flags = args[:sep]
prompt = args[sep + 1]

resume_id = None
if "--resume" in flags:
    resume_id = flags[flags.index("--resume") + 1]

model = "claude-sonnet-test"
if "--model" in flags:
    model = flags[flags.index("--model") + 1]

if prompt == "SLOW":
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "csess-slow", "model": model}), flush=True)
    time.sleep(10)
    raise SystemExit(0)

if prompt == "FAIL":
    print("simulated stderr failure", file=sys.stderr, flush=True)
    raise SystemExit(3)

session_id = resume_id or "csess-001"
print(json.dumps({
    "type": "system",
    "subtype": "init",
    "session_id": session_id,
    "model": model,
    "tools": ["Read", "Bash"],
    "cwd": str(pathlib.Path.cwd()),
}), flush=True)

reply = f"echo:{prompt}" if not resume_id else f"resumed({resume_id}):{prompt}"
for ch in [reply[:5], reply[5:]]:
    if ch:
        print(json.dumps({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": ch}},
        }), flush=True)

print(json.dumps({
    "type": "assistant",
    "session_id": session_id,
    "message": {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "checking project"},
            {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": "README.md"}},
            {"type": "text", "text": reply},
        ],
    },
}), flush=True)

print(json.dumps({
    "type": "user",
    "session_id": session_id,
    "message": {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "file contents", "is_error": False},
        ],
    },
}), flush=True)

print(json.dumps({
    "type": "result",
    "subtype": "success",
    "session_id": session_id,
    "result": reply,
    "is_error": False,
    "total_cost_usd": 0.0125,
    "duration_ms": 150,
    "usage": {"input_tokens": 10, "output_tokens": 20},
}), flush=True)
'''


class WebApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.subproject = self.workspace / "subapp"
        self.subproject.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.data_dir = self.root / "webdata"

        self.fake_claude = self.root / "fake_claude.py"
        self.fake_claude.write_text(FAKE_CLAUDE_SCRIPT, encoding="utf-8")

        args = argparse.Namespace(
            host="127.0.0.1",
            port=0,
            token="secret-test-token",
            no_auth=False,
            claude_command=shlex.join([sys.executable, str(self.fake_claude)]),
            cwd=self.workspace,
            workspace_root=[self.workspace],
            allow_any_cwd=False,
            data_dir=self.data_dir,
            model=None,
            permission_mode=None,
            allowed_tools=None,
            max_turns=None,
            login_shell="never",
            cors_origin="*",
        )
        self.server, self.token = create_server_from_args(args)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def request_json(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        token: str | None = "secret-test-token",
    ) -> tuple[int, dict]:
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def stream_sse(self, path: str, body: dict) -> tuple[int, list[tuple[str, dict]]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(
                "POST",
                path,
                body=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
            )
            resp = conn.getresponse()
            events: list[tuple[str, dict]] = []
            current_event = "message"
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8").rstrip("\r\n")
                if not line:
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    current_event = line[6:].strip()
                elif line.startswith("data:"):
                    payload = line[5:].strip()
                    events.append((current_event, json.loads(payload)))
            return resp.status, events
        finally:
            conn.close()

    def test_html_health_and_auth(self) -> None:
        with urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("claudetool Web", html)

        status, health = self.request_json("GET", "/api/health", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(health["auth_required"])
        self.assertTrue(health["claude_available"])
        self.assertIn("2.0.99", health["claude_version"])

        status, _ = self.request_json("GET", "/api/sessions", token=None)
        self.assertEqual(status, 401)
        status, _ = self.request_json("GET", "/api/sessions", token="wrong")
        self.assertEqual(status, 401)

        status, ses = self.request_json("GET", "/api/sessions?token=secret-test-token", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(ses["sessions"], [])

    def test_workspace_isolation(self) -> None:
        status, err = self.request_json("POST", "/api/sessions", {"cwd": str(self.outside)})
        self.assertEqual(status, 403)
        self.assertIn("工作目录", err["error"])

        status, created = self.request_json("POST", "/api/sessions", {"cwd": str(self.subproject)})
        self.assertEqual(status, 201)
        self.assertEqual(created["session"]["cwd"], str(self.subproject.resolve()))

    def test_session_streaming_resume_and_persistence(self) -> None:
        status, created = self.request_json("POST", "/api/sessions", {"title": "测试项目"})
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        # First turn: SSE stream
        status, events = self.stream_sse(f"/api/sessions/{sid}/chat", {"prompt": "hello", "stream": True})
        self.assertEqual(status, 200)
        names = [name for name, _ in events]
        self.assertIn("start", names)
        self.assertIn("init", names)
        self.assertIn("delta", names)
        self.assertIn("message", names)
        self.assertIn("tool_result", names)
        self.assertEqual(names[-1], "done")

        done = dict(events)["done"]
        self.assertFalse(done["is_error"])
        self.assertEqual(done["claude_session_id"], "csess-001")
        self.assertEqual(done["result"], "echo:hello")

        # Second turn: blocking JSON verifies --resume csess-001
        status, reply2 = self.request_json(
            "POST",
            f"/api/sessions/{sid}/chat",
            {"prompt": "follow up", "stream": False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(reply2["result"], "resumed(csess-001):follow up")

        # Verify persisted history + cost
        status, detail = self.request_json("GET", f"/api/sessions/{sid}")
        self.assertEqual(status, 200)
        session = detail["session"]
        self.assertEqual(len(session["messages"]), 4)
        self.assertAlmostEqual(session["total_cost_usd"], 0.025, places=6)
        self.assertEqual(session["messages"][1]["tool_uses"][0]["name"], "Read")
        self.assertEqual(session["messages"][1]["tool_results"][0]["content"], "file contents")

        # Rename & delete
        status, updated = self.request_json("PATCH", f"/api/sessions/{sid}", {"title": "新标题"})
        self.assertEqual(status, 200)
        self.assertEqual(updated["session"]["title"], "新标题")

        status, deleted = self.request_json("DELETE", f"/api/sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])

    def test_direct_chat_and_openai_endpoint(self) -> None:
        status, data = self.request_json("POST", "/api/chat", {"prompt": "quick ping"})
        self.assertEqual(status, 200)
        self.assertEqual(data["result"], "echo:quick ping")
        self.assertTrue(data["session_id"])

        # Non-streaming OpenAI compatible
        status, oai = self.request_json(
            "POST",
            "/v1/chat/completions",
            {"model": "claude-sonnet-test", "messages": [{"role": "user", "content": "hi oai"}], "stream": False},
        )
        self.assertEqual(status, 200)
        self.assertEqual(oai["object"], "chat.completion")
        self.assertEqual(oai["choices"][0]["message"]["content"], "echo:hi oai")

        # Streaming OpenAI compatible
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps({"messages": [{"role": "user", "content": "stream oai"}], "stream": True}).encode(),
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
            self.assertIn("chat.completion.chunk", body)
            self.assertIn("data: [DONE]", body)
        finally:
            conn.close()

    def test_error_exit_and_stop_active_run(self) -> None:
        status, fail_res = self.request_json("POST", "/api/chat", {"prompt": "FAIL"})
        self.assertEqual(status, 502)
        self.assertTrue(fail_res["is_error"])
        self.assertIn("simulated stderr failure", fail_res["error"])

        status, created = self.request_json("POST", "/api/sessions", {"title": "slow"})
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        result_holder: dict[str, object] = {}

        def run_slow() -> None:
            result_holder["res"] = self.stream_sse(f"/api/sessions/{sid}/chat", {"prompt": "SLOW", "stream": True})

        t = threading.Thread(target=run_slow, daemon=True)
        t.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self.server.context.runner.is_running(sid):
                break
            time.sleep(0.05)
        self.assertTrue(self.server.context.runner.is_running(sid))

        # Concurrent run on same session must be rejected
        status, conflict = self.request_json("POST", f"/api/sessions/{sid}/chat", {"prompt": "hi", "stream": False})
        self.assertEqual(status, 409)
        self.assertIn("正在生成", conflict["error"])

        status, stopped = self.request_json("POST", f"/api/sessions/{sid}/stop", {})
        self.assertEqual(status, 200)
        self.assertTrue(stopped["stopped"])

        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        status, events = result_holder["res"]  # type: ignore[misc]
        self.assertEqual(status, 200)
        done = dict(events)["done"]
        self.assertTrue(done["cancelled"])

    def test_cli_entrypoints_help(self) -> None:
        root = Path(__file__).resolve().parents[1]
        cmd = [sys.executable, str(root / "claudetool-web"), "--help"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--port", res.stdout)

    def test_no_auth_allows_direct_access(self) -> None:
        args = argparse.Namespace(
            host="127.0.0.1",
            port=0,
            token=None,
            random_token=False,
            no_auth=True,
            claude_command=shlex.join([sys.executable, str(self.fake_claude)]),
            cwd=self.workspace,
            workspace_root=[self.workspace],
            allow_any_cwd=False,
            data_dir=self.root / "webdata-open",
            model=None,
            permission_mode=None,
            allowed_tools=None,
            max_turns=None,
            login_shell="never",
            cors_origin=None,
        )
        open_server, open_token = create_server_from_args(args)
        self.assertIsNone(open_token)
        open_port = open_server.server_address[1]
        open_thread = threading.Thread(target=open_server.serve_forever, daemon=True)
        open_thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{open_port}/api/health", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(health["auth_required"])
                self.assertEqual(health["auth_mode"], "none")
            req = Request(
                f"http://127.0.0.1:{open_port}/api/chat",
                data=json.dumps({"prompt": "direct open"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                reply = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(reply["result"], "echo:direct open")
        finally:
            open_server.shutdown()
            open_server.server_close()

    def test_two_step_server_login_accounts_and_history_isolation(self) -> None:
        args = argparse.Namespace(
            host="127.0.0.1",
            port=0,
            token=None,
            random_token=False,
            no_auth=False,
            server_user=["root"],
            server_password="srv-root-password",
            claude_command=shlex.join([sys.executable, str(self.fake_claude)]),
            cwd=self.workspace,
            workspace_root=[self.workspace],
            allow_any_cwd=False,
            data_dir=self.root / "webdata-accounts",
            model=None,
            permission_mode=None,
            allowed_tools=None,
            max_turns=None,
            login_shell="never",
            cors_origin=None,
        )
        srv, tok = create_server_from_args(args)
        self.assertIsNone(tok)
        self.assertEqual(srv.context.auth.auth_mode, "accounts")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def call_with(opener, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=10) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            alice_opener = build_opener(HTTPCookieProcessor(CookieJar()))
            # Must verify server first
            st, _ = call_with(alice_opener, "GET", "/api/sessions")
            self.assertEqual(st, 401)
            st, _ = call_with(alice_opener, "POST", "/api/auth/register", {"username": "alice", "password": "pw1234"})
            self.assertEqual(st, 403)

            # Wrong server password triggers rate limit after 5 attempts
            for _ in range(5):
                st, _ = call_with(alice_opener, "POST", "/api/auth/server-login", {"username": "root", "password": "bad"})
                self.assertEqual(st, 401)
            st, rate_err = call_with(alice_opener, "POST", "/api/auth/server-login", {"username": "root", "password": "srv-root-password"})
            self.assertEqual(st, 429)
            self.assertIn("再试", rate_err["error"])
            srv.context.auth.limiter.reset("srv:127.0.0.1")

            # Correct server password unlocks Step 2
            st, s_res = call_with(alice_opener, "POST", "/api/auth/server-login", {"username": "root", "password": "srv-root-password"})
            self.assertEqual(st, 200)
            self.assertTrue(s_res["server_verified"] if "server_verified" in s_res else s_res["ok"])

            # Register alice & chat
            st, r_res = call_with(alice_opener, "POST", "/api/auth/register", {"username": "alice", "password": "alice-pw"})
            self.assertEqual(st, 201)
            self.assertEqual(r_res["username"], "alice")

            st, chat_res = call_with(alice_opener, "POST", "/api/chat", {"prompt": "alice secret prompt"})
            self.assertEqual(st, 200)
            alice_sid = chat_res["session_id"]

            # Logout user only, register bob -> bob must not see alice's sessions
            st, _ = call_with(alice_opener, "POST", "/api/auth/logout", {"full": False})
            self.assertEqual(st, 200)
            st, _ = call_with(alice_opener, "POST", "/api/auth/register", {"username": "bob", "password": "bob-pw"})
            self.assertEqual(st, 201)
            st, bob_list = call_with(alice_opener, "GET", "/api/sessions")
            self.assertEqual(st, 200)
            self.assertEqual(bob_list["sessions"], [])
            st, _ = call_with(alice_opener, "GET", f"/api/sessions/{alice_sid}")
            self.assertEqual(st, 404)

            # Full lock & fresh browser login back into alice restores her history
            fresh_opener = build_opener(HTTPCookieProcessor(CookieJar()))
            st, _ = call_with(fresh_opener, "POST", "/api/auth/server-login", {"username": "root", "password": "srv-root-password"})
            self.assertEqual(st, 200)
            st, _ = call_with(fresh_opener, "POST", "/api/auth/login", {"username": "alice", "password": "alice-pw"})
            self.assertEqual(st, 200)
            st, alice_list = call_with(fresh_opener, "GET", "/api/sessions")
            self.assertEqual(st, 200)
            self.assertEqual(len(alice_list["sessions"]), 1)
            self.assertEqual(alice_list["sessions"][0]["id"], alice_sid)
            st, alice_detail = call_with(fresh_opener, "GET", f"/api/sessions/{alice_sid}")
            self.assertEqual(st, 200)
            self.assertEqual(alice_detail["session"]["messages"][0]["text"], "alice secret prompt")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_pam_ctypes_binding_rejects_unknown_user(self) -> None:
        ok, err = verify_pam_password("__nonexistent_ct_user__", "wrongpass")
        self.assertFalse(ok)
        self.assertTrue(err)

    def test_abrupt_client_disconnect_is_handled_quietly(self) -> None:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"\x16\x03\x01")
        status, health = self.request_json("GET", "/api/health", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

    def test_default_independent_per_user_workspaces(self) -> None:
        data_dir = self.root / "webdata-isolated-ws"
        args = argparse.Namespace(
            host="127.0.0.1",
            port=0,
            token=None,
            random_token=False,
            no_auth=False,
            server_user=["root"],
            server_password="pw",
            claude_command=shlex.join([sys.executable, str(self.fake_claude)]),
            cwd=None,
            workspaces_dir=None,
            workspace_root=[],
            allow_any_cwd=False,
            data_dir=data_dir,
            model=None,
            permission_mode=None,
            allowed_tools=None,
            max_turns=None,
            login_shell="never",
            cors_origin=None,
        )
        srv, _ = create_server_from_args(args)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def call_with(opener, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            req = Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=10) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            alice = build_opener(HTTPCookieProcessor(CookieJar()))
            call_with(alice, "POST", "/api/auth/server-login", {"username": "root", "password": "pw"})
            call_with(alice, "POST", "/api/auth/register", {"username": "alice", "password": "pw12"})

            st, ws_alice = call_with(alice, "GET", "/api/workspaces")
            self.assertEqual(st, 200)
            expected_alice = str((data_dir / "workspaces" / "alice").resolve())
            self.assertEqual(ws_alice["default_cwd"], expected_alice)
            self.assertNotEqual(ws_alice["default_cwd"], str(Path.cwd().resolve()))

            # Creating a project directory inside alice's workspace works; traversal fails
            st, bad_ws = call_with(alice, "POST", "/api/workspaces", {"name": "../escape"})
            self.assertEqual(st, 400)
            st, mk_ws = call_with(alice, "POST", "/api/workspaces", {"name": "demo-app"})
            self.assertEqual(st, 201)
            self.assertEqual(mk_ws["workspace"]["path"], str((data_dir / "workspaces" / "alice" / "demo-app").resolve()))

            # Bob gets his own separate workspace and cannot access alice's workspace
            bob = build_opener(HTTPCookieProcessor(CookieJar()))
            call_with(bob, "POST", "/api/auth/server-login", {"username": "root", "password": "pw"})
            call_with(bob, "POST", "/api/auth/register", {"username": "bob", "password": "pw12"})
            st, ws_bob = call_with(bob, "GET", "/api/workspaces")
            self.assertEqual(st, 200)
            self.assertEqual(ws_bob["default_cwd"], str((data_dir / "workspaces" / "bob").resolve()))
            st, forbidden = call_with(bob, "POST", "/api/sessions", {"cwd": expected_alice})
            self.assertEqual(forbidden.get("error") is not None, True)
            self.assertEqual(st, 403)

            # Legacy session whose saved cwd was outside the independent workspace auto-migrates
            legacy = srv.context.store.create_session(cwd=self.root, title="legacy", owner="alice")
            legacy["cwd"] = str(self.root / "old-tool-dir")
            srv.context.store.save_session(legacy)
            st, legacy_detail = call_with(alice, "GET", f"/api/sessions/{legacy['id']}")
            self.assertEqual(st, 200)
            self.assertEqual(legacy_detail["session"]["cwd"], expected_alice)
            st, legacy_chat = call_with(
                alice,
                "POST",
                f"/api/sessions/{legacy['id']}/chat",
                {"prompt": "migrated ok", "stream": False},
            )
            self.assertEqual(st, 200)
            self.assertEqual(legacy_chat["result"], "echo:migrated ok")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_file_upload_list_download_delete_and_security(self) -> None:
        boundary = "----TestBoundary7890"
        bin_payload = bytes(range(256)) * 4
        text_payload = "你好 Claude，这是上传的测试内容\n".encode("utf-8")
        multipart = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="cwd"\r\n\r\n'
            f"{self.subproject}\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="notes.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n"
        ).encode("utf-8") + text_payload + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="sample.bin"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8") + bin_payload + f"\r\n--{boundary}--\r\n".encode("utf-8")

        req = Request(
            f"http://127.0.0.1:{self.port}/api/files/upload",
            data=multipart,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        with urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 201)
            up_data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(len(up_data["files"]), 2)
        self.assertEqual((self.subproject / "notes.txt").read_bytes(), text_payload)
        self.assertEqual((self.subproject / "sample.bin").read_bytes(), bin_payload)

        # Raw octet-stream upload into nested subdir
        raw_req = Request(
            f"http://127.0.0.1:{self.port}/api/files/upload?filename=docs/hello.md",
            data=b"# hello\n",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/octet-stream",
            },
            method="POST",
        )
        with urlopen(raw_req, timeout=10) as resp:
            self.assertEqual(resp.status, 201)
        self.assertEqual((self.workspace / "docs" / "hello.md").read_bytes(), b"# hello\n")

        # Reject path traversal on upload and download
        bad_req = Request(
            f"http://127.0.0.1:{self.port}/api/files/upload?filename=../escape.txt",
            data=b"bad",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/octet-stream"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            urlopen(bad_req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

        # List files
        from urllib.parse import urlencode
        qs = urlencode({"cwd": str(self.subproject)})
        st, listed = self.request_json("GET", f"/api/files?{qs}")
        self.assertEqual(st, 200)
        names = [f["relative_path"] for f in listed["files"]]
        self.assertEqual(names, ["notes.txt", "sample.bin"])

        # Download binary file and verify exact bytes
        dl_qs = urlencode({"cwd": str(self.subproject), "path": "sample.bin"})
        dl_req = Request(
            f"http://127.0.0.1:{self.port}/api/files/download?{dl_qs}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urlopen(dl_req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), bin_payload)

        # Delete file
        st, deleted = self.request_json("DELETE", f"/api/files?{dl_qs}")
        self.assertEqual(st, 200)
        self.assertTrue(deleted["deleted"])
        self.assertFalse((self.subproject / "sample.bin").exists())

    def test_register_limit_per_ip_and_persistence(self) -> None:
        data_dir = self.root / "webdata-reglimit"

        def make_srv():
            args = argparse.Namespace(
                host="127.0.0.1",
                port=0,
                token=None,
                random_token=False,
                no_auth=False,
                server_user=["root"],
                server_password="pw",
                max_register_per_ip=3,
                trust_proxy=False,
                claude_command=shlex.join([sys.executable, str(self.fake_claude)]),
                cwd=None,
                workspaces_dir=None,
                workspace_root=[],
                allow_any_cwd=False,
                data_dir=data_dir,
                model=None,
                permission_mode=None,
                allowed_tools=None,
                max_turns=None,
                login_shell="never",
                cors_origin=None,
            )
            srv, _ = create_server_from_args(args)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            return srv

        srv = make_srv()
        port = srv.server_address[1]

        def call_reg(opener, username: str, extra_headers: dict | None = None) -> tuple[int, dict]:
            req = Request(
                f"http://127.0.0.1:{port}/api/auth/register",
                data=json.dumps({"username": username, "password": "pw1234"}).encode("utf-8"),
                headers={"Content-Type": "application/json", **(extra_headers or {})},
                method="POST",
            )
            try:
                with opener.open(req, timeout=10) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            opener = build_opener(HTTPCookieProcessor(CookieJar()))
            srv_req = Request(
                f"http://127.0.0.1:{port}/api/auth/server-login",
                data=json.dumps({"username": "root", "password": "pw"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(srv_req, timeout=10) as r:
                self.assertEqual(r.status, 200)

            for uname in ("u1", "u2", "u3"):
                st, res = call_reg(opener, uname)
                self.assertEqual(st, 201, res)

            # 4th registration request from same IP must fail with 429
            st, blocked = call_reg(opener, "u4")
            self.assertEqual(st, 429)
            self.assertIn("3", blocked["error"])
        finally:
            srv.shutdown()
            srv.server_close()

        # Restarting server against same data_dir preserves the per-IP registration limit
        srv2 = make_srv()
        port = srv2.server_address[1]
        try:
            opener2 = build_opener(HTTPCookieProcessor(CookieJar()))
            srv_req2 = Request(
                f"http://127.0.0.1:{port}/api/auth/server-login",
                data=json.dumps({"username": "root", "password": "pw"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener2.open(srv_req2, timeout=10) as r:
                self.assertEqual(r.status, 200)
            st, blocked2 = call_reg(opener2, "u5")
            self.assertEqual(st, 429)
            self.assertIn("3", blocked2["error"])

            # Without --trust-proxy, non-loopback peer IP would ignore XFF; with loopback, XFF overrides
            # Verify XFF from loopback can simulate another client IP and succeed
            st, other_ip = call_reg(opener2, "u5", {"X-Forwarded-For": "198.51.100.10"})
            self.assertEqual(st, 201, other_ip)
        finally:
            srv2.shutdown()
            srv2.server_close()


if __name__ == "__main__":
    unittest.main()
