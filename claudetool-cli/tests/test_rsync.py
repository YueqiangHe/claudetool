import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from claudetool_cli.main import Remote


class RsyncCompatibilityTests(unittest.TestCase):
    def test_mixed_versions_and_openrsync(self):
        versions = [
            ('rsync  version 3.2.8  protocol version 31', True),
            ('rsync  version 3.0.0  protocol version 30', True),
            ('rsync  version 2.6.9  protocol version 29', False),
            ('openrsync: protocol version 29\nrsync version 2.6.9 compatible', False),
        ]
        for local_version, local_support in versions:
            for remote_version, remote_support in versions:
                with self.subTest(local=local_version, remote=remote_version):
                    remote = Remote({'host': 'test', 'remote_root': '/work'})
                    replies = [
                        subprocess.CompletedProcess([], 0, local_version),
                        subprocess.CompletedProcess([], 0,
                                                    '--protect-args' if local_support else ''),
                        subprocess.CompletedProcess([], 0, json.dumps({
                            'path': '/work/project', 'rsync_version': remote_version,
                            'rsync_protect_args': remote_support})),
                        subprocess.CompletedProcess([], 0),
                    ]
                    with patch('claudetool_cli.main.subprocess.run', side_effect=replies) as run:
                        remote.prepare('id', create=True)
                        remote.sync(Path('/local project'), '/work/project', [], upload=True)
                    self.assertEqual('--protect-args' in run.call_args.args[0],
                                     local_support and remote_support)
                    self.assertIn(local_version.splitlines()[0], remote.rsync_versions)
                    self.assertIn(remote_version.splitlines()[0], remote.rsync_versions)


if __name__ == '__main__':
    unittest.main()
