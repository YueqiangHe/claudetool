from __future__ import annotations

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import uuid


DEFAULT_EXCLUDES = [
    ".claudetool", ".git", ".env", ".env.*", "node_modules", ".venv",
    "venv", "__pycache__", ".DS_Store",
]


def say(message):
    print(f"[claudetool] {message}", file=sys.stderr, flush=True)


def save_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temp.chmod(0o600)
    temp.replace(path)


def entry(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return {"kind": "link", "target": os.readlink(path)}
    if stat.S_ISDIR(info.st_mode):
        return {"kind": "dir"}
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"不支持同步特殊文件：{path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"kind": "file", "sha256": digest.hexdigest(),
            "mode": stat.S_IMODE(info.st_mode) & 0o777}


def snapshot(root, excludes):
    """Patterns match any basename, identically to rsync's slashless excludes."""
    result = {}

    def walk(directory):
        for child in sorted(directory.iterdir()):
            if any(fnmatch.fnmatchcase(child.name, pattern) for pattern in excludes):
                continue
            item = entry(child)
            name = child.relative_to(root).as_posix()
            result[name] = item
            if item["kind"] == "dir":
                walk(child)

    walk(root)
    return result


def safe_parents(root, relative):
    parent = root
    for part in Path(relative).parts[:-1]:
        parent = parent / part
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            return False
    return True


def install_entry(source, destination, item):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if item["kind"] == "dir":
        destination.mkdir(exist_ok=True)
        return
    temporary = destination.parent / (".claudetool-tmp-" + uuid.uuid4().hex)
    try:
        if item["kind"] == "link":
            temporary.symlink_to(item["target"])
        else:
            shutil.copyfile(source, temporary)
            temporary.chmod(item["mode"])
        os.replace(temporary, destination)
    finally:
        if temporary.is_symlink() or temporary.exists():
            temporary.unlink()


def merge(project, incoming, baseline, excludes, conflicts_dir):
    """Three-way merge at file granularity; never follow project symlinks."""
    remote = snapshot(incoming, excludes)
    local = snapshot(project, excludes)
    changes = [name for name in set(baseline) | set(remote)
               if baseline.get(name) != remote.get(name)]
    conflicts = []
    blocked = []
    applied = 0

    def conflict(name, reason):
        conflicts_dir.mkdir(parents=True, exist_ok=True)
        item = remote.get(name)
        artifact = None
        if item is not None:
            artifact = f"remote-{len(conflicts) + 1:04d}"
            target = conflicts_dir / artifact
            source = incoming / name
            if item["kind"] == "dir":
                shutil.copytree(source, target, symlinks=True)
            elif item["kind"] == "link":
                target.symlink_to(item["target"])
            else:
                shutil.copy2(source, target)
        conflicts.append({"path": name, "reason": reason,
                          "remote_deleted": item is None, "remote_copy": artifact})
        blocked.append(name)

    # First handle directories that disappear or change type as whole subtrees.
    for name in sorted(changes, key=lambda n: (n.count("/"), n)):
        before, after = baseline.get(name), remote.get(name)
        if not before or before["kind"] != "dir" or (after and after["kind"] == "dir"):
            continue
        if any(name == p or name.startswith(p + "/") for p in blocked):
            continue
        prefix = name + "/"
        old_tree = {k: v for k, v in baseline.items() if k == name or k.startswith(prefix)}
        now_tree = {k: v for k, v in local.items() if k == name or k.startswith(prefix)}
        if safe_parents(project, name) and entry(project / name) == after:
            blocked.append(name)
            continue
        if not safe_parents(project, name) or old_tree != now_tree:
            conflict(name, "目录在本地也发生了变化")
            continue
        # Excluded files must also survive a remote directory deletion/replacement.
        all_children = snapshot(project / name, [])
        tracked_children = {k[len(prefix):]: v for k, v in old_tree.items() if k.startswith(prefix)}
        if all_children != tracked_children:
            conflict(name, "目录包含未同步的本地文件")
            continue
        shutil.rmtree(project / name)
        if after:
            install_entry(incoming / name, project / name, after)
        blocked.append(name)
        applied += 1

    # Parents before children, so newly created directories exist when needed.
    for name in sorted(changes, key=lambda n: (n.count("/"), n)):
        if any(name == p or name.startswith(p + "/") for p in blocked):
            continue
        before, after, current = baseline.get(name), remote.get(name), local.get(name)
        if not safe_parents(project, name):
            conflict(name, "本地父路径已变成文件或符号链接")
            continue
        if current == after:
            continue
        if current != before:
            conflict(name, "本地与远端同时修改了此路径")
            continue
        target = project / name
        if after is None:
            target.unlink()
        else:
            # Only directory removals/replacements above can remove a directory.
            if current and current["kind"] != after["kind"]:
                target.unlink()
            install_entry(incoming / name, target, after)
        applied += 1

    if conflicts:
        save_json(conflicts_dir / "report.json", conflicts)
    return applied, conflicts


REMOTE_PREPARE = r'''
import json, pathlib, shutil, subprocess, sys
root, project_id, create = sys.argv[1:]
base = pathlib.Path(root).expanduser().absolute() / project_id
marker = base / 'owner.json'
work = base / 'project'
if marker.exists():
    if json.loads(marker.read_text()).get('project_id') != project_id:
        raise SystemExit('workspace owner mismatch')
elif create == 'yes':
    if base.exists() and any(base.iterdir()):
        raise SystemExit('refusing to use an unmanaged nonempty workspace')
    base.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({'project_id': project_id}))
else:
    raise SystemExit('workspace marker missing; refusing to sync')
if work.is_symlink():
    raise SystemExit('workspace must not be a symlink')
if create == 'yes':
    work.mkdir(exist_ok=True)
elif not work.is_dir():
    raise SystemExit('workspace missing; refusing to treat it as deleted files')
if not shutil.which('rsync'):
    raise SystemExit('server requires rsync')
version = subprocess.run(['rsync', '--version'], capture_output=True, text=True, check=True).stdout
help_text = subprocess.run(['rsync', '--help'], capture_output=True, text=True, check=True).stdout
print(json.dumps({'path': str(work), 'rsync_version': version,
                  'rsync_protect_args': '--protect-args' in help_text or '--secluded-args' in help_text}))
'''


class Remote:
    def __init__(self, config):
        self.config = config
        self.host = config["host"]
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]*", self.host):
            raise RuntimeError("SSH 地址格式无效；请使用 user@hostname 或 SSH 配置别名")
        self.ssh = ["ssh", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
                    "-o", "ServerAliveCountMax=3"]
        if config.get("port") is not None:
            self.ssh += ["-p", str(config["port"])]
        if config.get("identity"):
            self.ssh += ["-i", str(Path(config["identity"]).expanduser())]

    def prepare(self, project_id, create):
        version = subprocess.run(["rsync", "--version"], capture_output=True,
                                 text=True, check=True).stdout
        help_text = subprocess.run(["rsync", "--help"], capture_output=True,
                                   text=True, check=True).stdout
        command = shlex.join(["python3", "-c", REMOTE_PREPARE,
                              self.config["remote_root"], project_id, "yes" if create else "no"])
        result = subprocess.run(self.ssh + [self.host, command], stdout=subprocess.PIPE,
                                text=True, check=True)
        try:
            info = json.loads(result.stdout)
            self.protect_args = (info["rsync_protect_args"] and
                                 ("--protect-args" in help_text or "--secluded-args" in help_text))
            def label(output):
                return " / ".join(line.strip() for line in output.splitlines()
                                  if "version" in line.lower()) or output.strip()
            self.rsync_versions = f"本机 {label(version)}；远端 {label(info['rsync_version'])}"
            say(f"rsync 版本：{self.rsync_versions}")
            path = info["path"]
            # Legacy rsync passes this path through the remote shell. Limit it
            # to literal shell-safe characters; never silently lose quoting.
            if not self.protect_args:
                if not re.fullmatch(r"/[A-Za-z0-9_./-]+", path):
                    raise RuntimeError(
                        f"旧版 rsync 无法安全同步此远端路径：{path}。"
                        f"{self.rsync_versions}。请将两端升级为 rsync 3.x，"
                        "或用 --remote-root 指定仅含字母、数字、_、-、.、/ 的绝对路径。")
                say("rsync 使用旧版兼容模式（远端路径已通过安全检查）。")
            return path
        except (ValueError, KeyError) as exc:
            raise RuntimeError("远端返回了无效路径；请检查 shell 启动脚本是否向 stdout 输出内容") from exc

    def sync(self, local, remote_path, excludes, upload=False):
        command = ["rsync", "-rltp", "--links", "--checksum"]
        if self.protect_args:
            command += ["--protect-args"]
        command += ["-e", shlex.join(self.ssh)]
        for pattern in excludes:
            command += ["--exclude", pattern]
        remote_spec = f"{self.host}:{remote_path}/"
        if upload:
            command += ["--delete", "--", str(local) + "/", remote_spec]
        else:
            command += ["--", remote_spec, str(local) + "/"]
        subprocess.run(command, check=True)

    def terminal(self, remote_path, arguments):
        command = shlex.split(self.config["claude_command"]) + arguments
        if not command:
            raise RuntimeError("Claude Code 启动命令不能为空")
        executable = shlex.quote(command[0])
        invocation = shlex.join(command)
        inner = (
            "cd -- " + shlex.quote(remote_path) + " || exit $?; "
            "if ! type -- " + executable + " >/dev/null 2>&1; then "
            "printf '%s\\n' " + shlex.quote(
                f"[claudetool] 远端交互式 Bash 找不到命令：{command[0]}。"
                "请手动登录服务器运行 type -a claude，"
                "再用 claudetool init --claude-command /实际路径/claude 配置。"
            ) + " >&2; exit 127; fi; "
            "if [[ $(type -t -- " + executable + ") == file ]]; then exec "
            + invocation + "; else builtin eval -- " + shlex.quote(invocation) + "; fi"
        )
        # Interactive mode prevents .bashrc's common early-return guard from
        # skipping PATH/nvm setup. Functions cannot be exec'd, and aliases need
        # a second parse after startup files have loaded (eval receives only our
        # shell-quoted argv, never a raw user-supplied shell command).
        return subprocess.call(self.ssh + ["-tt", self.host, "bash -lic " + shlex.quote(inner)])


def parser():
    result = argparse.ArgumentParser(
        description="在远端运行真实 Claude Code，终端透传并同步当前项目（Linux/macOS）。",
        epilog="传给 Claude Code 的参数放在 -- 后，例如：claudetool -- --resume")
    result.add_argument("action", nargs="?", choices=["run", "init", "pull"], default="run")
    result.add_argument("--project", type=Path, default=Path.cwd(), help="本地项目目录")
    result.add_argument("--host", help="SSH 地址，如 user@server 或 SSH 配置别名")
    result.add_argument("--port", type=int, help="SSH 端口，默认遵循 SSH 配置（通常为 22）")
    result.add_argument("--identity", help="SSH 私钥路径；私钥只在本地使用")
    result.add_argument("--remote-root", help="服务器工作区根目录，默认 ~/.cache/claudetool/workspaces")
    result.add_argument("--claude-command", help="远端启动命令，默认 claude；支持命令和参数")
    result.add_argument("--exclude", action="append", help="额外排除的名称模式，可重复，不支持 / 路径")
    return result


def pull(project, state, pending):
    remote = Remote(pending["config"])
    path = remote.prepare(pending["project_id"], create=False)
    if path != pending["remote_path"]:
        raise RuntimeError("远端工作区路径改变，拒绝回传")
    say("下载远端结果并合并本地修改……")
    with tempfile.TemporaryDirectory(prefix="pull-", dir=state) as temporary:
        incoming = Path(temporary)
        remote.sync(incoming, path, pending["excludes"])
        applied, conflicts = merge(project, incoming, pending["baseline"],
                                   pending["excludes"], state / "conflicts" / pending["session"])
    (state / "pending.json").unlink()
    say(f"已应用 {applied} 项远端变化，发现 {len(conflicts)} 项冲突。")
    if conflicts:
        say(f"本地冲突文件已保留；远端副本和报告：{state / 'conflicts' / pending['session']}")
    return 2 if conflicts else 0


def execute(args, claude_args):
    project = args.project.expanduser().resolve()
    if not project.is_dir():
        raise RuntimeError(f"项目目录不存在：{project}")
    state = project / ".claudetool"
    if state.is_symlink():
        raise RuntimeError(".claudetool 不能是符号链接")
    state.mkdir(mode=0o700, exist_ok=True)
    with (state / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("此项目已有 claudetool 会话运行") from exc
        config_path = state / "config.json"
        config = json.loads(config_path.read_text()) if config_path.exists() else {}
        for key in ("host", "port", "identity", "remote_root", "claude_command"):
            if getattr(args, key) is not None:
                config[key] = getattr(args, key)
        config.setdefault("port", None)
        config.setdefault("remote_root", "~/.cache/claudetool/workspaces")
        config.setdefault("claude_command", "claude")
        if args.exclude is not None:
            config["exclude"] = args.exclude
        extras = config.get("exclude", [])
        if any(not pattern or "/" in pattern or pattern.startswith("-") for pattern in extras):
            raise RuntimeError("--exclude 只支持不含 / 的名称模式，例如 '*.bin'")
        excludes = DEFAULT_EXCLUDES + extras
        pending_path = state / "pending.json"
        if args.action == "pull":
            if not pending_path.exists():
                say("没有等待回传的会话。")
                return 0
            return pull(project, state, json.loads(pending_path.read_text()))
        if not config.get("host"):
            raise RuntimeError("请先运行 claudetool init --host user@server")
        if config["port"] is not None and not 1 <= config["port"] <= 65535:
            raise RuntimeError("SSH 端口必须在 1–65535 之间")
        remote = Remote(config)
        if args.action == "init":
            save_json(config_path, config)
            say(f"配置已保存：{config_path}。在此项目目录运行 claudetool 即可启动。")
            return 0
        if pending_path.exists():
            raise RuntimeError("上次会话尚未回传。请先运行 claudetool pull，避免覆盖远端结果。")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RuntimeError("请在交互式终端运行 claudetool；不支持管道或重定向")
        for program in ("ssh", "rsync"):
            if not shutil.which(program):
                raise RuntimeError(f"本机需要安装 {program}")
        project_id = hashlib.sha256((socket.gethostname() + "\0" + str(project)).encode()).hexdigest()[:24]
        say(f"连接 {config['host']}，准备项目工作区……")
        remote_path = remote.prepare(project_id, create=True)
        # Freeze the upload source so the baseline describes precisely the files
        # sent, even when an editor changes the original project during transfer.
        with tempfile.TemporaryDirectory(prefix="upload-", dir=state) as temporary:
            staging = Path(temporary)
            command = ["rsync", "-rltp", "--links"]
            for pattern in excludes:
                command += ["--exclude", pattern]
            subprocess.run(command + ["--", str(project) + "/", str(staging) + "/"], check=True)
            baseline = snapshot(staging, excludes)
            say("上传项目（排除 .git、.env、依赖目录等）……")
            remote.sync(staging, remote_path, excludes, upload=True)
        pending = {"session": uuid.uuid4().hex, "project_id": project_id,
                   "remote_path": remote_path, "config": config,
                   "excludes": excludes, "baseline": baseline}
        save_json(pending_path, pending)
        say("已进入远端 Claude Code；正常退出后会回传文件。")
        try:
            result = remote.terminal(remote_path, claude_args)
        except KeyboardInterrupt:
            result = 130
        except OSError:
            say("启动失败；恢复连接后运行 claudetool pull 回传文件。")
            raise
        if result == 255:
            say("SSH 连接中断。确认远端进程已停止后，运行 claudetool pull 回传结果。")
            return result
        merge_result = pull(project, state, pending)
        return result if result else merge_result


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--" in arguments:
        separator = arguments.index("--")
        own, forwarded = arguments[:separator], arguments[separator + 1:]
    else:
        own, forwarded = arguments, []
    args = parser().parse_args(own)
    if args.action != "run" and forwarded:
        parser().error("只有 run 支持转发 Claude Code 参数")
    try:
        return execute(args, forwarded)
    except KeyboardInterrupt:
        say("操作已中断；如有未回传会话，请运行 claudetool pull。")
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        say(f"错误：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
