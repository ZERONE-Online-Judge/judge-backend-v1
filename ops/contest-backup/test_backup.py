import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

import backup


class BackupTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(backup, "HOME", self.root))

    def test_inventory_shares_exported_snapshot(self):
        session = MagicMock()
        session.__enter__.return_value = session
        session.stdout = io.StringIO("00AB-1234-1\n")
        session.returncode = 0
        session.communicate.return_value = ('{"counts":{"contests":1},"contests":[{"title":"Test"}]}', None)
        with patch.object(backup.sp, "Popen", return_value=session), patch.object(
                backup.select, "select", return_value=([session.stdout], [], [])), patch.object(backup, "pg_dump") as dump:
            backup.export_database(self.root)
        self.assertIn("--snapshot=00AB-1234-1", dump.call_args.args[0])
        self.assertIn("pg_export_snapshot", session.stdin.write.call_args.args[0])
        self.assertIn(backup.INVENTORY, session.communicate.call_args.args[0])
        self.assertEqual(json.loads((self.root / "inventory.json").read_text())["counts"]["contests"], 1)

    def test_wedged_snapshot_cleans_only_its_own_container(self):
        process = MagicMock()
        process.__enter__.return_value = process
        process.poll.return_value = None
        command = ["docker", "run", "--rm", "example"]
        with patch.object(backup.sp, "Popen", return_value=process), patch.object(backup.sp, "run") as cleanup, \
                patch.object(backup.time, "monotonic", side_effect=[0, 670]), self.assertRaises(TimeoutError):
            backup.save_snapshot(command)
        process.kill.assert_called_once()
        self.assertTrue(command[3].startswith("zoj-contest-snapshot-"))
        cleanup.assert_called_once_with(["docker", "rm", "-f", command[3]], timeout=20, check=False)

    def test_unreadable_snapshot_never_replaces_success(self):
        previous = self.root / "last-success"
        previous.write_text('{"history":[]}')
        summary = json.dumps({"message_type": "summary", "total_files_processed": 200, "snapshot_id": "aabbccdd"}).encode()
        def redis(*args, stdout, **kwargs):
            stdout.write(b"RDB")
        with patch.object(backup, "run", return_value=b"deploy_minio_data "), patch.object(
                backup, "export_database", return_value={"contests": [], "counts": {"contests": 0}}), patch.object(
                backup, "pg_dump"), patch.object(backup.sp, "run", side_effect=redis), patch.object(
                backup, "restic", side_effect=[summary, b""]), self.assertRaisesRegex(RuntimeError, "unreadable"):
            backup.backup(self.root, 123)
        self.assertEqual(previous.read_text(), '{"history":[]}')
        self.assertEqual(json.loads((self.root / "progress.json").read_text())["stage"], "finalizing")
