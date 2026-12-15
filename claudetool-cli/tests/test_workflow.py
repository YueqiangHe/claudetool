"""Exercise real rsync + CLI + PTY with a local stand-in for SSH transport."""
import json
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from claudetool_cli.main import REMOTE_PREPARE


@unittest.skipUnless(shutil.which("rsync"), "requires rsync")
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        (self.project / "source.txt").write_text("original")
        (self.project / "delete.txt").write_text("delete me")
        (self.project / ".env").write_text("secret")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        fake_ssh = self.bin / "ssh"
        fake_ssh.write_text('''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
while args and args[0].startswith('-'):
    option = args.pop(0)
    if option in ('-o', '-p', '-i', '-l'):
        args.pop(0)
args.pop(0)  # hostname
os.execv('/bin/sh', ['/bin/sh', '-c', ' '.join(args)])
''')
        fake_ssh.chmod(0o755)
        self.agent = self.root / "fake agent.py"
        self.agent.write_text('''import os, pathlib, sys
assert sys.stdin.isatty() and sys.stdout.isatty()
assert sys.argv[1:] == ['--test-value', 'argument with spaces']
root = pathlib.Path.cwd()
assert (root / 'source.txt').read_text() == 'original'
assert not (root / '.env').exists()
print('\\x1b[32mTERMINAL_OK\\x1b[0m', flush=True)
assert input() == 'hello remote'
(root / 'source.txt').write_text('remote edit')
(root / 'delete.txt').unlink()
(root / 'new.bin').write_bytes(bytes(range(256)))
if os.environ.get('LOCAL_EDIT'):
    (pathlib.Path(os.environ['LOCAL_EDIT']) / 'source.txt').write_text('local edit')
raise SystemExit(int(os.environ.get('AGENT_EXIT', '0')))
''')
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env["PATH"]
        self.cli = Path(__file__).resolve().parents[1] / "claudetool"
        import shlex
        setup = self.invoke("init", "--host", "test-server", "--remote-root",
                            str(self.root / "remote workspaces"), "--claude-command",
                            shlex.join([sys.executable, str(self.agent)]))
        self.assertEqual(setup.returncode, 0, setup.stderr)

    def invoke(self, *args):
        return subprocess.run([sys.executable, str(self.cli), *args], cwd=self.project,
                              env=self.env, text=True, capture_output=True, timeout=15)

    def session(self):
        master, slave = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, str(self.cli), "--", "--test-value", "argument with spaces"],
            cwd=self.project, env=self.env, stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        output = bytearray()
        sent = False
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                readable, _, _ = select.select([master], [], [], 0.1)
                if readable:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                    if b"TERMINAL_OK" in output and not sent:
                        os.write(master, b"hello remote\n")
                        sent = True
                if process.poll() is not None and not readable:
                    break
            if process.poll() is None:
                process.kill()
                self.fail("workflow timed out: " + output.decode(errors="replace"))
            process.wait()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(master)
        return process.returncode, output.decode(errors="replace")

    def test_full_interactive_workflow(self):
        code, output = self.session()
        self.assertEqual(code, 0, output)
        self.assertIn("\x1b[32mTERMINAL_OK\x1b[0m", output)
        self.assertEqual((self.project / "source.txt").read_text(), "remote edit")
        self.assertFalse((self.project / "delete.txt").exists())
        self.assertEqual((self.project / "new.bin").read_bytes(), bytes(range(256)))
        self.assertEqual((self.project / ".env").read_text(), "secret")
        self.assertFalse((self.project / ".claudetool/pending.json").exists())

    def legacy_rsync(self):
        # Emulate macOS rsync's unsupported option while running real transfers.
        wrapper = self.bin / "rsync"
        wrapper.write_text("#!/usr/bin/env python3\n" +
            "import os, sys\n" +
            "if sys.argv[1:] == ['--version']:\n"
            "    print('rsync  version 2.6.9  protocol version 29'); sys.exit(0)\n"
            "if sys.argv[1:] == ['--help']:\n"
            "    print('usage: rsync [options] source destination'); sys.exit(0)\n"
            "if '--protect-args' in sys.argv:\n"
            "    sys.exit('unrecognized option --protect-args')\n" +
            f"os.execv({shutil.which('rsync')!r}, ['rsync'] + sys.argv[1:])\n")
        wrapper.chmod(0o755)

    def test_legacy_rsync_full_workflow(self):
        self.legacy_rsync()
        setup = self.invoke("init", "--remote-root", str(self.root / "legacy-workspaces"))
        self.assertEqual(setup.returncode, 0, setup.stderr)
        code, output = self.session()
        self.assertEqual(code, 0, output)
        self.assertIn("2.6.9", output)
        self.assertIn("旧版兼容模式", output)
        self.assertEqual((self.project / "source.txt").read_text(), "remote edit")
        self.assertEqual((self.project / ".env").read_text(), "secret")

    def test_legacy_rsync_rejects_unsafe_remote_path_before_upload(self):
        self.legacy_rsync()
        code, output = self.session()
        self.assertEqual(code, 1, output)
        self.assertIn("2.6.9", output)
        self.assertIn("--remote-root", output)
        self.assertNotIn("TERMINAL_OK", output)
        self.assertFalse((self.project / ".claudetool/pending.json").exists())

    def test_disconnected_session_blocks_upload_and_can_pull(self):
        self.env["AGENT_EXIT"] = "255"
        code, output = self.session()
        self.assertEqual(code, 255, output)
        self.assertEqual((self.project / "source.txt").read_text(), "original")
        pending = self.project / ".claudetool/pending.json"
        self.assertTrue(pending.exists())
        blocked = self.invoke()
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("claudetool pull", blocked.stderr)
        recovered = self.invoke("pull")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual((self.project / "source.txt").read_text(), "remote edit")
        self.assertFalse(pending.exists())

    def test_workflow_preserves_concurrent_local_edit(self):
        self.env["LOCAL_EDIT"] = str(self.project)
        code, output = self.session()
        self.assertEqual(code, 2, output)
        self.assertEqual((self.project / "source.txt").read_text(), "local edit")
        reports = list((self.project / ".claudetool/conflicts").glob("*/report.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text())
        self.assertEqual(report[0]["path"], "source.txt")
        self.assertEqual((reports[0].parent / report[0]["remote_copy"]).read_text(), "remote edit")

    def test_missing_remote_workspace_is_not_treated_as_delete(self):
        self.env["AGENT_EXIT"] = "255"
        code, output = self.session()
        self.assertEqual(code, 255, output)
        pending = self.project / ".claudetool/pending.json"
        state = json.loads(pending.read_text())
        shutil.rmtree(state["remote_path"])
        recovered = self.invoke("pull")
        self.assertNotEqual(recovered.returncode, 0)
        self.assertTrue(pending.exists())
        self.assertTrue((self.project / "delete.txt").exists())

    def test_remote_helper_refuses_unmanaged_workspace(self):
        root = self.root / "unmanaged"
        directory = root / "project-id"
        directory.mkdir(parents=True)
        (directory / "keep").write_text("existing")
        result = subprocess.run([sys.executable, "-c", REMOTE_PREPARE,
                                 str(root), "project-id", "yes"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((directory / "keep").read_text(), "existing")


if __name__ == "__main__":
    unittest.main()
