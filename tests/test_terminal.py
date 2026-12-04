import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from claudetool_cli.main import Remote


class TerminalStartupTests(unittest.TestCase):
    def launch(self, startup, executable="claude", arguments=None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            rc = root / "bashrc"
            # Match the common .bashrc guard that broke noninteractive startup.
            rc.write_text('[[ $- != *i* ]] && return\n' + startup)
            remote = Remote({"host": "example", "claude_command": executable})
            with patch("claudetool_cli.main.subprocess.call", return_value=0) as call:
                remote.terminal(str(root), arguments or [])
            shell = shlex.split(call.call_args.args[0][-1])
            self.assertEqual(shell[:2], ["bash", "-lic"])
            # Isolate from the test runner user's actual login startup files.
            return subprocess.run(
                ["bash", "--noprofile", "--rcfile", str(rc), "-ic", shell[2]],
                capture_output=True, text=True,
                env={**os.environ, "HOME": str(root)}, timeout=10)

    def test_function_from_interactive_startup_and_literal_arguments(self):
        result = self.launch('claude() { printf "<%s>\\n" "$@"; }\n',
                             arguments=["hello world", "$(touch SHOULD_NOT_EXIST)", "a'b"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "<hello world>\n<$(touch SHOULD_NOT_EXIST)>\n<a'b>\n")

    def test_alias_from_interactive_startup(self):
        result = self.launch("alias claude='printf \"alias:%s\\n\"'\n", arguments=["works"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "alias:works\n")

    def test_executable_path_and_spaces(self):
        result = self.launch("", executable="/usr/bin/printf", arguments=["%s", "hello world"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "hello world")

    def test_missing_command_has_actionable_diagnostic(self):
        result = self.launch("", executable="claudetool_nonexistent_command_98172")
        self.assertEqual(result.returncode, 127)
        self.assertIn("type -a claude", result.stderr)
        self.assertIn("--claude-command", result.stderr)


if __name__ == "__main__":
    unittest.main()
