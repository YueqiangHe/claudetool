from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid


SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PERMISSION_MODES = (
    "default",
    "acceptEdits",
    "plan",
    "bypassPermissions",
    "dontAsk",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def save_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp." + uuid.uuid4().hex[:8])
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)


def validate_session_id(session_id: str) -> str:
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("无效的会话 ID")
    return session_id


def _extract_text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


@dataclass
class WebConfig:
    claude_command: str = "claude"
    default_cwd: Path | None = None
    workspace_roots: list[Path] = field(default_factory=list)
    allow_any_cwd: bool = False
    data_dir: Path = field(default_factory=lambda: Path("~/.cache/claudetool/web").expanduser())
    workspaces_dir: Path | None = None
    default_model: str | None = None
    default_permission_mode: str | None = None
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    max_turns: int | None = None
    use_login_shell: str = "auto"  # auto | always | never
    extra_args: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        self.workspaces_base = (
            Path(self.workspaces_dir).expanduser().resolve()
            if self.workspaces_dir is not None
            else (self.data_dir / "workspaces").resolve()
        )
        self.explicit_roots = [Path(p).expanduser().resolve() for p in self.workspace_roots]
        self.custom_cwd = self.default_cwd is not None
        if self.default_cwd is None:
            if self.explicit_roots:
                self.default_cwd = self.explicit_roots[0]
            else:
                self.default_cwd = (self.workspaces_base / "default").resolve()
                self.default_cwd.mkdir(parents=True, exist_ok=True)
        else:
            self.default_cwd = Path(self.default_cwd).expanduser().resolve()

        roots = list(self.explicit_roots)
        if not self.allow_any_cwd:
            if not roots:
                roots = [self.default_cwd]
            elif not any(self.default_cwd == r or self.default_cwd.is_relative_to(r) for r in roots):
                roots.append(self.default_cwd)
        self.workspace_roots = roots

    def default_cwd_for(self, owner: str | None = None) -> Path:
        if self.custom_cwd or self.explicit_roots:
            return self.default_cwd  # type: ignore[return-value]
        if not owner or owner == "_default":
            folder = "default"
        else:
            folder = re.sub(r"[^A-Za-z0-9_.-]", "_", owner).strip("._") or "user"
        path = (self.workspaces_base / folder).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    def workspace_roots_for(self, owner: str | None = None) -> list[Path]:
        if self.custom_cwd or self.explicit_roots:
            return list(self.workspace_roots)
        return [self.default_cwd_for(owner)]

    def resolve_cwd(self, raw_cwd: str | None, *, owner: str | None = None) -> Path:
        base = self.default_cwd_for(owner)
        if not raw_cwd:
            target = base
        else:
            candidate = Path(raw_cwd).expanduser()
            if not candidate.is_absolute():
                candidate = base / candidate
            target = candidate.resolve()
        if not target.exists() or not target.is_dir():
            raise ValueError(f"工作目录不存在：{target}")
        if not self.allow_any_cwd:
            roots = self.workspace_roots_for(owner)
            if not any(target == root or target.is_relative_to(root) for root in roots):
                raise PermissionError(f"工作目录不在允许的范围内：{target}")
        return target

    def create_workspace(self, name: str, *, owner: str | None = None) -> Path:
        cleaned = name.strip()
        if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned or cleaned.startswith("."):
            raise ValueError("目录名称无效（不能包含路径分隔符或以 . 开头）")
        if not re.fullmatch(r"[A-Za-z0-9\u4e00-\u9fff_.-]{1,64}", cleaned):
            raise ValueError("目录名称包含不支持的字符")
        base = self.default_cwd_for(owner)
        target = (base / cleaned).resolve()
        if not self.allow_any_cwd:
            roots = self.workspace_roots_for(owner)
            if not any(target == root or target.is_relative_to(root) for root in roots):
                raise PermissionError(f"工作目录不在允许的范围内：{target}")
        target.mkdir(parents=True, exist_ok=True)
        return target

    def list_workspaces(self, *, owner: str | None = None, max_items: int = 200) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        seen: set[Path] = set()

        def add_dir(path: Path, kind: str) -> None:
            resolved = path.resolve()
            if resolved in seen or not resolved.is_dir():
                return
            seen.add(resolved)
            entries.append({"path": str(resolved), "name": resolved.name or str(resolved), "kind": kind})

        add_dir(self.default_cwd_for(owner), "default")
        for root in self.workspace_roots_for(owner):
            add_dir(root, "root")
            try:
                for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                    if len(entries) >= max_items:
                        break
                    if child.name.startswith("."):
                        continue
                    if child.is_dir() and not child.is_symlink():
                        add_dir(child, "project")
            except OSError:
                continue
        return entries

    @staticmethod
    def safe_workspace_target(base: Path, raw_rel: str) -> tuple[Path, str]:
        if not isinstance(raw_rel, str):
            raise ValueError("文件名无效")
        cleaned = raw_rel.strip().replace("\\", "/")
        if not cleaned or "\0" in cleaned or cleaned.startswith("/"):
            raise ValueError("文件路径不能以 / 开头或包含空字符")
        parts = [p for p in cleaned.split("/") if p != ""]
        if not parts or any(p in (".", "..") for p in parts):
            raise ValueError("文件路径不能包含 . 或 ..")
        if any(p == ".git" for p in parts):
            raise PermissionError("不允许操作 .git 目录")
        cur = base
        for part in parts[:-1]:
            cur = cur / part
            if cur.is_symlink() or (cur.exists() and not cur.is_dir()):
                raise PermissionError(f"父路径不是安全目录：{part}")
        target = cur / parts[-1]
        if target.is_symlink():
            raise PermissionError("不允许操作符号链接文件")
        resolved_base = base.resolve()
        resolved_target = (cur.resolve() / parts[-1]) if cur.exists() else (resolved_base.joinpath(*parts))
        if not resolved_target.is_relative_to(resolved_base) or resolved_target == resolved_base:
            raise PermissionError("目标路径超出工作区范围")
        return target, "/".join(parts)

    def save_uploaded_file(
        self,
        base: Path,
        raw_name: str,
        data: bytes,
        *,
        overwrite: bool = True,
    ) -> dict[str, object]:
        target, rel = self.safe_workspace_target(base, raw_name)
        if not overwrite and target.exists():
            raise FileExistsError(f"文件已存在：{rel}")
        if target.exists() and target.is_dir():
            raise ValueError(f"目标路径已存在同名目录：{rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.parent / (".claudetool-upload-" + uuid.uuid4().hex[:8])
        try:
            temp.write_bytes(data)
            os.replace(temp, target)
        finally:
            if temp.is_symlink() or temp.exists():
                temp.unlink()
        return {
            "name": target.name,
            "relative_path": rel,
            "path": str(target),
            "size": len(data),
        }

    def list_workspace_files(self, base: Path, *, max_items: int = 300) -> list[dict[str, object]]:
        skip_names = {".git", "__pycache__", "node_modules", ".venv", "venv", ".claudetool"}
        items: list[dict[str, object]] = []
        resolved_base = base.resolve()

        def walk(directory: Path) -> None:
            if len(items) >= max_items:
                return
            try:
                children = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                if len(items) >= max_items:
                    break
                if child.name in skip_names or child.name.startswith(".claudetool-"):
                    continue
                if child.is_symlink():
                    continue
                try:
                    st = child.lstat()
                except OSError:
                    continue
                rel = child.relative_to(resolved_base).as_posix()
                if child.is_dir():
                    items.append({
                        "name": child.name,
                        "relative_path": rel,
                        "kind": "dir",
                        "size": 0,
                        "mtime": int(st.st_mtime),
                    })
                    walk(child)
                elif child.is_file():
                    items.append({
                        "name": child.name,
                        "relative_path": rel,
                        "kind": "file",
                        "size": int(st.st_size),
                        "mtime": int(st.st_mtime),
                    })

        walk(resolved_base)
        return items

    def delete_workspace_file(self, base: Path, raw_rel: str) -> bool:
        target, _ = self.safe_workspace_target(base, raw_rel)
        if not target.exists():
            return False
        if target.is_dir():
            raise ValueError("暂不支持通过此接口删除目录")
        target.unlink()
        return True


class SessionStore:
    def __init__(self, data_dir: Path, default_cwd: Path) -> None:
        self.sessions_dir = data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.default_cwd = default_cwd
        self._lock = threading.RLock()

    def _path_for(self, session_id: str) -> Path:
        validate_session_id(session_id)
        return self.sessions_dir / f"{session_id}.json"

    def list_sessions(self, *, owner: str | None = None) -> list[dict]:
        with self._lock:
            items: list[dict] = []
            for path in self.sessions_dir.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if owner is not None and data.get("owner", "_default") != owner:
                    continue
                items.append(self._summary(data))
            items.sort(key=lambda s: s.get("updated_at", ""), reverse=True)
            return items

    @staticmethod
    def _summary(data: dict) -> dict:
        messages = data.get("messages", [])
        last_preview = ""
        for msg in reversed(messages):
            text = (msg.get("text") or "").strip()
            if text:
                last_preview = text[:120]
                break
        return {
            "id": data["id"],
            "owner": data.get("owner", "_default"),
            "title": data.get("title") or "新对话",
            "cwd": data.get("cwd"),
            "claude_session_id": data.get("claude_session_id"),
            "model": data.get("model"),
            "permission_mode": data.get("permission_mode"),
            "message_count": len(messages),
            "total_cost_usd": data.get("total_cost_usd", 0.0),
            "last_preview": last_preview,
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
        }

    def create_session(
        self,
        *,
        cwd: Path,
        title: str | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
        system_prompt: str | None = None,
        session_id: str | None = None,
        owner: str = "_default",
    ) -> dict:
        with self._lock:
            sid = validate_session_id(session_id) if session_id else uuid.uuid4().hex[:16]
            path = self._path_for(sid)
            if path.exists():
                raise ValueError(f"会话已存在：{sid}")
            now = utc_now_iso()
            session = {
                "id": sid,
                "owner": owner,
                "title": (title or "").strip() or "新对话",
                "cwd": str(cwd),
                "claude_session_id": None,
                "model": (model or "").strip() or None,
                "permission_mode": (permission_mode or "").strip() or None,
                "system_prompt": (system_prompt or "").strip() or None,
                "created_at": now,
                "updated_at": now,
                "total_cost_usd": 0.0,
                "messages": [],
            }
            save_json(path, session)
            return session

    def get_session(self, session_id: str, *, owner: str | None = None) -> dict | None:
        with self._lock:
            path = self._path_for(session_id)
            if not path.exists():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            if owner is not None and data.get("owner", "_default") != owner:
                return None
            return data

    def save_session(self, session: dict) -> dict:
        with self._lock:
            sid = validate_session_id(session["id"])
            session["updated_at"] = utc_now_iso()
            save_json(self._path_for(sid), session)
            return session

    def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        cwd: Path | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
        system_prompt: str | None = None,
        owner: str | None = None,
    ) -> dict | None:
        with self._lock:
            session = self.get_session(session_id, owner=owner)
            if session is None:
                return None
            if title is not None:
                cleaned = title.strip()
                if cleaned:
                    session["title"] = cleaned
            if cwd is not None:
                session["cwd"] = str(cwd)
            if model is not None:
                session["model"] = model.strip() or None
            if permission_mode is not None:
                session["permission_mode"] = permission_mode.strip() or None
            if system_prompt is not None:
                session["system_prompt"] = system_prompt.strip() or None
            return self.save_session(session)

    def delete_session(self, session_id: str, *, owner: str | None = None) -> bool:
        with self._lock:
            if self.get_session(session_id, owner=owner) is None:
                return False
            path = self._path_for(session_id)
            path.unlink()
            return True


@dataclass
class ActiveRun:
    run_id: str
    session_id: str
    process: subprocess.Popen[str] | None = None
    cancelled: bool = False
    started_at: float = field(default_factory=time.monotonic)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def cancel(self) -> bool:
        with self.lock:
            self.cancelled = True
            proc = self.process
        if proc is None or proc.poll() is not None:
            return False
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            try:
                proc.terminate()
            except OSError:
                return False
        threading.Timer(3.0, self._force_kill, args=(proc,)).start()
        return True

    @staticmethod
    def _force_kill(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            try:
                proc.kill()
            except OSError:
                pass


class ClaudeRunner:
    def __init__(self, config: WebConfig, store: SessionStore) -> None:
        self.config = config
        self.store = store
        self._runs_lock = threading.Lock()
        self._active_runs: dict[str, ActiveRun] = {}
        self._probe_lock = threading.Lock()
        self._probe_cache: dict[str, object] | None = None

    def _base_command(self) -> list[str]:
        parts = shlex.split(self.config.claude_command)
        if not parts:
            raise RuntimeError("Claude Code 启动命令不能为空")
        return parts

    def _should_use_login_shell(self, executable: str) -> bool:
        mode = self.config.use_login_shell
        if mode == "always":
            return True
        if mode == "never":
            return False
        # auto: direct exec when binary is resolvable or explicit path exists
        candidate = Path(executable).expanduser()
        if "/" in executable and candidate.exists():
            return False
        if shutil.which(executable):
            return False
        return bool(shutil.which("bash"))

    def _build_popen_args(self, cmd: list[str], cwd: Path) -> tuple[list[str], bool]:
        if not self._should_use_login_shell(cmd[0]):
            return cmd, False
        executable = shlex.quote(cmd[0])
        invocation = shlex.join(cmd)
        inner = (
            "cd -- " + shlex.quote(str(cwd)) + " || exit $?; "
            "if ! type -- " + executable + " >/dev/null 2>&1; then "
            "printf '%s\\n' " + shlex.quote(
                f"[claudetool-web] 交互式 Bash 找不到命令：{cmd[0]}。"
                "请通过 --claude-command 指定实际可执行路径。"
            ) + " >&2; exit 127; fi; "
            "if [[ $(type -t -- " + executable + ") == file ]]; then exec "
            + invocation + "; else builtin eval -- " + shlex.quote(invocation) + "; fi"
        )
        return ["bash", "-lic", inner], True

    def inspect_claude(self, refresh: bool = False) -> dict[str, object]:
        with self._probe_lock:
            if self._probe_cache is not None and not refresh:
                return dict(self._probe_cache)
            cmd = self._base_command()
            info: dict[str, object] = {
                "available": False,
                "version": None,
                "supports_include_partial": False,
                "supports_append_system_prompt": False,
                "command": self.config.claude_command,
            }
            try:
                v_args, _ = self._build_popen_args(cmd + ["--version"], self.config.default_cwd)
                v_res = subprocess.run(
                    v_args,
                    cwd=self.config.default_cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if v_res.returncode == 0 and v_res.stdout.strip():
                    info["available"] = True
                    info["version"] = v_res.stdout.strip().splitlines()[0]
                elif shutil.which(cmd[0]) or Path(cmd[0]).expanduser().exists():
                    info["available"] = True
            except (OSError, subprocess.SubprocessError):
                info["available"] = bool(shutil.which(cmd[0]) or Path(cmd[0]).expanduser().exists())

            try:
                h_args, _ = self._build_popen_args(cmd + ["--help"], self.config.default_cwd)
                h_res = subprocess.run(
                    h_args,
                    cwd=self.config.default_cwd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                help_text = (h_res.stdout or "") + "\n" + (h_res.stderr or "")
                if h_res.returncode == 0:
                    info["available"] = True
                    info["supports_include_partial"] = "--include-partial-messages" in help_text
                    info["supports_append_system_prompt"] = "--append-system-prompt" in help_text
            except (OSError, subprocess.SubprocessError):
                pass

            self._probe_cache = info
            return dict(info)

    def active_session_ids(self) -> list[str]:
        with self._runs_lock:
            return list(self._active_runs.keys())

    def is_running(self, session_id: str) -> bool:
        with self._runs_lock:
            return session_id in self._active_runs

    def stop_session(self, session_id: str) -> bool:
        with self._runs_lock:
            run = self._active_runs.get(session_id)
        if run is None:
            return False
        return run.cancel()

    def build_claude_command(
        self,
        *,
        prompt: str,
        claude_session_id: str | None,
        model: str | None,
        permission_mode: str | None,
        system_prompt: str | None,
        allowed_tools: list[str] | None,
        disallowed_tools: list[str] | None,
        max_turns: int | None,
    ) -> list[str]:
        probe = self.inspect_claude()
        cmd = self._base_command()
        cmd += ["-p", "--output-format", "stream-json", "--verbose"]
        if probe.get("supports_include_partial"):
            cmd += ["--include-partial-messages"]
        if claude_session_id:
            cmd += ["--resume", claude_session_id]
        eff_model = model or self.config.default_model
        if eff_model:
            cmd += ["--model", eff_model]
        eff_perm = permission_mode or self.config.default_permission_mode
        if eff_perm:
            cmd += ["--permission-mode", eff_perm]
        if system_prompt and not claude_session_id:
            flag = "--append-system-prompt" if probe.get("supports_append_system_prompt") else "--system-prompt"
            cmd += [flag, system_prompt]
        eff_allowed = allowed_tools if allowed_tools is not None else self.config.allowed_tools
        if eff_allowed:
            cmd += ["--allowedTools", ",".join(eff_allowed)]
        eff_disallowed = disallowed_tools if disallowed_tools is not None else self.config.disallowed_tools
        if eff_disallowed:
            cmd += ["--disallowedTools", ",".join(eff_disallowed)]
        eff_max_turns = max_turns if max_turns is not None else self.config.max_turns
        if eff_max_turns is not None:
            cmd += ["--max-turns", str(eff_max_turns)]
        if self.config.extra_args:
            cmd += self.config.extra_args
        cmd += ["--", prompt]
        return cmd

    def start_run(
        self,
        session_id: str,
        prompt: str,
        *,
        owner: str | None = None,
        model: str | None = None,
        permission_mode: str | None = None,
        allowed_tools: list[str] | None = None,
        disallowed_tools: list[str] | None = None,
        max_turns: int | None = None,
        include_raw: bool = False,
    ) -> queue.Queue[tuple[str, dict] | None]:
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise ValueError("消息内容不能为空")

        session = self.store.get_session(session_id, owner=owner)
        if session is None:
            raise KeyError(f"会话不存在：{session_id}")

        try:
            cwd = self.config.resolve_cwd(session.get("cwd"), owner=session.get("owner"))
        except (ValueError, PermissionError):
            if not self.config.custom_cwd and not self.config.explicit_roots and not self.config.allow_any_cwd:
                cwd = self.config.default_cwd_for(session.get("owner"))
                session["cwd"] = str(cwd)
            else:
                raise
        run_id = uuid.uuid4().hex[:12]
        run = ActiveRun(run_id=run_id, session_id=session_id)

        with self._runs_lock:
            if session_id in self._active_runs:
                raise RuntimeError("该会话正在生成回复，请等待完成或先停止")
            self._active_runs[session_id] = run

        # Record user message immediately so history stays consistent
        user_msg = {
            "id": uuid.uuid4().hex[:12],
            "role": "user",
            "text": prompt,
            "created_at": utc_now_iso(),
        }
        session["messages"].append(user_msg)
        if session.get("title") == "新对话" and len(session["messages"]) == 1:
            first_line = cleaned_prompt.splitlines()[0]
            session["title"] = first_line[:36] + ("…" if len(first_line) > 36 else "")
        self.store.save_session(session)

        events: queue.Queue[tuple[str, dict] | None] = queue.Queue()

        thread = threading.Thread(
            target=self._execute_run,
            args=(
                run,
                session,
                cwd,
                prompt,
                model or session.get("model"),
                permission_mode or session.get("permission_mode"),
                session.get("system_prompt"),
                allowed_tools,
                disallowed_tools,
                max_turns,
                include_raw,
                events,
            ),
            daemon=True,
        )
        thread.start()
        return events

    def _execute_run(
        self,
        run: ActiveRun,
        session: dict,
        cwd: Path,
        prompt: str,
        model: str | None,
        permission_mode: str | None,
        system_prompt: str | None,
        allowed_tools: list[str] | None,
        disallowed_tools: list[str] | None,
        max_turns: int | None,
        include_raw: bool,
        events: queue.Queue[tuple[str, dict] | None],
    ) -> None:
        claude_session_id = session.get("claude_session_id")
        events.put((
            "start",
            {
                "run_id": run.run_id,
                "session_id": run.session_id,
                "claude_session_id": claude_session_id,
                "cwd": str(cwd),
            },
        ))

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        delta_text_parts: list[str] = []
        delta_thinking_parts: list[str] = []
        tool_uses: list[dict] = []
        tool_results: list[dict] = []
        stderr_lines: list[str] = []
        final_result_text: str | None = None
        cost_usd: float | None = None
        duration_ms: int | None = None
        usage: dict | None = None
        is_error = False
        error_message: str | None = None
        exit_code: int | None = None
        proc: subprocess.Popen[str] | None = None

        try:
            cmd = self.build_claude_command(
                prompt=prompt,
                claude_session_id=claude_session_id,
                model=model,
                permission_mode=permission_mode,
                system_prompt=system_prompt,
                allowed_tools=allowed_tools,
                disallowed_tools=disallowed_tools,
                max_turns=max_turns,
            )
            popen_args, _ = self._build_popen_args(cmd, cwd)
            env = os.environ.copy()
            env.setdefault("NO_COLOR", "1")
            proc = subprocess.Popen(
                popen_args,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
            with run.lock:
                run.process = proc
                already_cancelled = run.cancelled
            if already_cancelled:
                run.cancel()

            def read_stderr() -> None:
                assert proc.stderr is not None
                for err_line in proc.stderr:
                    stripped = err_line.rstrip("\r\n")
                    if stripped:
                        stderr_lines.append(stripped)

            err_thread = threading.Thread(target=read_stderr, daemon=True)
            err_thread.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    events.put(("log", {"text": line}))
                    continue
                if not isinstance(obj, dict):
                    continue
                if include_raw:
                    events.put(("raw", obj))

                if isinstance(obj.get("session_id"), str) and obj["session_id"]:
                    claude_session_id = obj["session_id"]

                ev_type = obj.get("type")
                if ev_type == "system":
                    events.put((
                        "init",
                        {
                            "claude_session_id": claude_session_id,
                            "subtype": obj.get("subtype"),
                            "model": obj.get("model"),
                            "tools": obj.get("tools"),
                            "cwd": obj.get("cwd"),
                        },
                    ))
                elif ev_type == "stream_event":
                    inner = obj.get("event") or {}
                    if inner.get("type") == "content_block_delta":
                        delta = inner.get("delta") or {}
                        d_type = delta.get("type")
                        if d_type == "text_delta" and isinstance(delta.get("text"), str):
                            delta_text_parts.append(delta["text"])
                            events.put(("delta", {"kind": "text", "text": delta["text"]}))
                        elif d_type == "thinking_delta" and isinstance(delta.get("thinking"), str):
                            delta_thinking_parts.append(delta["thinking"])
                            events.put(("delta", {"kind": "thinking", "text": delta["thinking"]}))
                elif ev_type == "assistant":
                    msg = obj.get("message") or {}
                    content = msg.get("content")
                    msg_texts: list[str] = []
                    msg_thinking: list[str] = []
                    msg_tools: list[dict] = []
                    if isinstance(content, str):
                        msg_texts.append(content)
                    elif isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            b_type = block.get("type")
                            if b_type == "text" and isinstance(block.get("text"), str):
                                msg_texts.append(block["text"])
                            elif b_type == "thinking" and isinstance(block.get("thinking"), str):
                                msg_thinking.append(block["thinking"])
                            elif b_type == "tool_use":
                                tool_item = {
                                    "id": block.get("id") or "",
                                    "name": block.get("name") or "tool",
                                    "input": block.get("input"),
                                }
                                msg_tools.append(tool_item)
                                tool_uses.append(tool_item)
                    if msg_texts:
                        text_parts.extend(msg_texts)
                    if msg_thinking:
                        thinking_parts.extend(msg_thinking)
                    events.put((
                        "message",
                        {
                            "role": "assistant",
                            "text": "\n".join(msg_texts),
                            "thinking": "\n".join(msg_thinking),
                            "tool_uses": msg_tools,
                        },
                    ))
                elif ev_type == "user":
                    msg = obj.get("message") or {}
                    content = msg.get("content")
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                res_item = {
                                    "tool_use_id": block.get("tool_use_id") or "",
                                    "content": _extract_text_from_content(block.get("content")),
                                    "is_error": bool(block.get("is_error")),
                                }
                                tool_results.append(res_item)
                                events.put(("tool_result", res_item))
                elif ev_type == "result":
                    if isinstance(obj.get("result"), str):
                        final_result_text = obj["result"]
                    is_error = bool(obj.get("is_error"))
                    raw_cost = obj.get("total_cost_usd")
                    if raw_cost is None:
                        raw_cost = obj.get("cost_usd")
                    if isinstance(raw_cost, (int, float)):
                        cost_usd = float(raw_cost)
                    if isinstance(obj.get("duration_ms"), (int, float)):
                        duration_ms = int(obj["duration_ms"])
                    if isinstance(obj.get("usage"), dict):
                        usage = obj["usage"]
                    if is_error:
                        errs = obj.get("errors")
                        if isinstance(errs, list) and errs:
                            error_message = "; ".join(str(e) for e in errs)
                        elif final_result_text:
                            error_message = final_result_text
                        else:
                            error_message = f"Claude 执行返回错误（{obj.get('subtype') or 'error'}）"

            exit_code = proc.wait()
            err_thread.join(timeout=2.0)

            if run.cancelled:
                is_error = True
                error_message = "已停止生成"
            elif exit_code != 0 and not error_message:
                is_error = True
                tail = "\n".join(stderr_lines[-10:]).strip()
                error_message = tail or f"Claude 进程异常退出（退出码 {exit_code}）"
        except FileNotFoundError:
            is_error = True
            error_message = f"找不到 Claude Code 命令：{self.config.claude_command}"
        except Exception as exc:
            is_error = True
            error_message = str(exc)
        finally:
            if proc is not None:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            with self._runs_lock:
                self._active_runs.pop(run.session_id, None)

        full_text = (
            "\n\n".join(p for p in text_parts if p)
            if text_parts
            else ("".join(delta_text_parts) if delta_text_parts else (final_result_text or ""))
        )
        full_thinking = (
            "\n\n".join(p for p in thinking_parts if p)
            if thinking_parts
            else "".join(delta_thinking_parts)
        )

        if is_error and error_message and not full_text:
            full_text = f"错误：{error_message}"

        assistant_msg = {
            "id": uuid.uuid4().hex[:12],
            "role": "assistant",
            "text": full_text,
            "thinking": full_thinking,
            "tool_uses": tool_uses,
            "tool_results": tool_results,
            "cost_usd": cost_usd,
            "duration_ms": duration_ms,
            "usage": usage,
            "is_error": is_error,
            "cancelled": run.cancelled,
            "created_at": utc_now_iso(),
        }

        latest_session = self.store.get_session(run.session_id) or session
        latest_session["messages"].append(assistant_msg)
        if claude_session_id:
            latest_session["claude_session_id"] = claude_session_id
        if cost_usd is not None:
            latest_session["total_cost_usd"] = round(
                float(latest_session.get("total_cost_usd") or 0.0) + cost_usd, 8
            )
        self.store.save_session(latest_session)

        if is_error and not run.cancelled:
            events.put(("error", {"error": error_message or "执行失败", "exit_code": exit_code}))

        events.put((
            "done",
            {
                "run_id": run.run_id,
                "session_id": run.session_id,
                "claude_session_id": claude_session_id,
                "message": assistant_msg,
                "result": full_text,
                "cost_usd": cost_usd,
                "duration_ms": duration_ms,
                "usage": usage,
                "is_error": is_error,
                "cancelled": run.cancelled,
                "error": error_message,
                "exit_code": exit_code,
            },
        ))
        events.put(None)
