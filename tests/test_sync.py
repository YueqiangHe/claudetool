import json
from pathlib import Path
import shutil
import tempfile
import unittest

from claudetool_cli.main import DEFAULT_EXCLUDES, merge, snapshot


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "local"
        self.remote = self.root / "remote"
        self.conflicts = self.root / "conflicts"
        self.project.mkdir()

    def write(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def start(self):
        baseline = snapshot(self.project, DEFAULT_EXCLUDES)
        shutil.copytree(self.project, self.remote, symlinks=True)
        return baseline

    def finish(self, baseline):
        return merge(self.project, self.remote, baseline, DEFAULT_EXCLUDES, self.conflicts)

    def test_remote_changes_local_changes_and_deletions(self):
        for name in ["change", "local", "delete", "same-delete"]:
            self.write(self.project / name, "old")
        baseline = self.start()
        self.write(self.remote / "change", "new")
        self.write(self.project / "local", "local edit")
        (self.remote / "delete").unlink()
        (self.remote / "same-delete").unlink()
        (self.project / "same-delete").unlink()
        self.write(self.remote / "nested/new", "created")
        (self.remote / "empty").mkdir()
        _, conflicts = self.finish(baseline)
        self.assertEqual(conflicts, [])
        self.assertEqual((self.project / "change").read_text(), "new")
        self.assertEqual((self.project / "local").read_text(), "local edit")
        self.assertFalse((self.project / "delete").exists())
        self.assertEqual((self.project / "nested/new").read_text(), "created")
        self.assertTrue((self.project / "empty").is_dir())

    def test_conflict_saves_remote_and_preserves_local(self):
        self.write(self.project / "file", "old")
        baseline = self.start()
        self.write(self.project / "file", "local")
        self.write(self.remote / "file", "remote")
        _, conflicts = self.finish(baseline)
        self.assertEqual((self.project / "file").read_text(), "local")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual((self.conflicts / conflicts[0]["remote_copy"]).read_text(), "remote")
        self.assertEqual(json.loads((self.conflicts / "report.json").read_text()), conflicts)

    def test_remote_delete_conflicts_with_local_edit(self):
        self.write(self.project / "file", "old")
        baseline = self.start()
        self.write(self.project / "file", "local")
        (self.remote / "file").unlink()
        _, conflicts = self.finish(baseline)
        self.assertTrue(conflicts[0]["remote_deleted"])
        self.assertEqual((self.project / "file").read_text(), "local")

    def test_deleted_directory_preserves_new_local_and_excluded_files(self):
        self.write(self.project / "dir/file", "old")
        baseline = self.start()
        self.write(self.project / "dir/.env", "private")
        shutil.rmtree(self.remote / "dir")
        _, conflicts = self.finish(baseline)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual((self.project / "dir/.env").read_text(), "private")
        self.assertEqual((self.project / "dir/file").read_text(), "old")

    def test_deleted_directory_conflicts_with_local_child_edit(self):
        self.write(self.project / "dir/file", "old")
        baseline = self.start()
        self.write(self.project / "dir/file", "new local")
        shutil.rmtree(self.remote / "dir")
        _, conflicts = self.finish(baseline)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual((self.project / "dir/file").read_text(), "new local")

    def test_file_directory_transitions(self):
        self.write(self.project / "a", "old")
        self.write(self.project / "b/child", "old")
        baseline = self.start()
        (self.remote / "a").unlink()
        self.write(self.remote / "a/new", "new")
        shutil.rmtree(self.remote / "b")
        self.write(self.remote / "b", "new file")
        _, conflicts = self.finish(baseline)
        self.assertEqual(conflicts, [])
        self.assertEqual((self.project / "a/new").read_text(), "new")
        self.assertEqual((self.project / "b").read_text(), "new file")

    def test_repeat_merge_after_directory_replacement_is_idempotent(self):
        self.write(self.project / "dir/file", "old")
        baseline = self.start()
        shutil.rmtree(self.remote / "dir")
        self.write(self.remote / "dir", "replacement")
        self.finish(baseline)
        applied, conflicts = self.finish(baseline)
        self.assertEqual((applied, conflicts), (0, []))

    def test_symlink_parent_never_writes_outside_project(self):
        self.write(self.project / "dir/file", "old")
        baseline = self.start()
        external = self.root / "external"
        external.mkdir()
        shutil.rmtree(self.project / "dir")
        (self.project / "dir").symlink_to(external, target_is_directory=True)
        self.write(self.remote / "dir/new", "remote")
        self.write(self.remote / "dir/file", "remote")
        _, conflicts = self.finish(baseline)
        self.assertEqual(len(conflicts), 2)
        self.assertEqual(list(external.iterdir()), [])

    def test_binary_executable_and_symlink(self):
        baseline = self.start()
        (self.remote / "binary").write_bytes(bytes(range(256)))
        (self.remote / "binary").chmod(0o755)
        (self.remote / "link").symlink_to("binary")
        _, conflicts = self.finish(baseline)
        self.assertEqual(conflicts, [])
        self.assertEqual((self.project / "binary").read_bytes(), bytes(range(256)))
        self.assertEqual((self.project / "binary").stat().st_mode & 0o777, 0o755)
        self.assertTrue((self.project / "link").is_symlink())

    def test_same_change_is_not_conflict(self):
        self.write(self.project / "file", "old")
        baseline = self.start()
        self.write(self.project / "file", "same")
        self.write(self.remote / "file", "same")
        applied, conflicts = self.finish(baseline)
        self.assertEqual((applied, conflicts), (0, []))

    def test_excluded_files_are_not_tracked(self):
        for name in [".git/config", ".env", "nested/.env.local", "node_modules/x", ".claudetool/config.json"]:
            self.write(self.project / name, "private")
        self.write(self.project / "src/main.py", "code")
        result = snapshot(self.project, DEFAULT_EXCLUDES)
        self.assertEqual(set(result), {"nested", "src", "src/main.py"})


if __name__ == "__main__":
    unittest.main()
