import contextlib
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("snapshots", ROOT / "scripts/snapshots.py")
snap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snap)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mac-setup test ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.backups = self.home / snap.STATE
        self.rc = self.home / ".bashrc"

    def cli(self, *args, fail=False):
        result = subprocess.run(
            [ROOT / args[0], *args[1:]], cwd=self.home,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode != 0, fail, result.stdout + result.stderr)
        return result.stderr if fail else result.stdout

    def backup(self):
        self.cli("backup.sh")
        return max(self.backups.iterdir()).name

    def preview(self, stamp):
        result = self.cli("restore.sh", "--id", stamp, "--dry-run")
        match = re.search(r"--confirm ([0-9a-f]{16})", result)
        self.assertIsNotNone(match, result)
        return match[1]

    def apply(self, stamp):
        self.cli("restore.sh", "--id", stamp, "--confirm", self.preview(stamp))

    def setup_backup(self, keys):
        with contextlib.redirect_stdout(io.StringIO()):
            return snap.snapshot(self.home, keys, purpose="setup")

    def record(self, stamp, key):
        snap.record_change(self.home, stamp, key, snap.capture(self.home, key)[0])

    def test_read_only(self):
        self.assertEqual(self.cli("backup.sh", "--dry-run").count("missing"), 9)
        self.cli("restore.sh", "--list")
        self.cli("restore.sh", "--latest")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_restore_permission_content_and_undo(self):
        self.rc.write_bytes(b"\x00\xffbefore\n")
        self.rc.chmod(0o640)
        stamp = self.backup()
        folder = self.backups / stamp
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for item in folder.iterdir():
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600)
        self.rc.write_text("after")
        self.rc.chmod(0o600)
        self.assertIn("--confirm", self.cli("restore.sh", "--latest"))
        self.assertEqual(self.rc.read_text(), "after")
        self.apply(stamp)
        self.assertEqual(self.rc.read_bytes(), b"\x00\xffbefore\n")
        self.assertEqual(stat.S_IMODE(self.rc.stat().st_mode), 0o640)
        self.assertNotIn("--confirm", self.cli("restore.sh", "--latest"))
        undo = max(self.backups.iterdir()).name
        self.assertIn("undo", self.cli("restore.sh", "--list"))
        self.apply(undo)
        self.assertEqual(self.rc.read_text(), "after")

    def test_preserve_unknown_new_file(self):
        stamp = self.backup()
        self.rc.write_text("mine")
        self.assertIn("保護", self.cli("restore.sh", "--id", stamp))
        self.assertEqual(self.rc.read_text(), "mine")

    def test_applied_files_and_manual_edits(self):
        stamp = self.setup_backup(["bashrc", "inputrc", "bash_profile"])
        self.rc.write_text("managed")
        self.record(stamp, "bashrc")
        personal = self.home / ".inputrc"
        personal.write_text("managed")
        self.record(stamp, "inputrc")
        personal.write_text("edited after installation")
        other = self.home / ".bash_profile"
        other.write_text("no record")
        self.apply(stamp)
        self.assertFalse(self.rc.exists())
        self.assertEqual(personal.read_text(), "edited after installation")
        self.assertEqual(other.read_text(), "no record")
        self.apply(max(self.backups.iterdir()).name)
        self.assertEqual(self.rc.read_text(), "managed")

    def test_symbolic_links_are_not_followed(self):
        dest = self.home / "other"
        dest.write_text("private")
        self.rc.symlink_to("元のリンク")
        stamp = self.backup()
        self.rc.unlink()
        self.rc.symlink_to(dest)
        self.apply(stamp)
        self.assertEqual(os.readlink(self.rc), "元のリンク")
        self.assertEqual(dest.read_text(), "private")

    def test_non_ascii_and_spaces(self):
        path = self.home / snap.TARGETS["settings.json"]
        path.parent.mkdir(parents=True)
        path.write_text("テスト")
        stamp = self.backup()
        path.unlink()
        self.apply(stamp)
        self.assertEqual(path.read_text(), "テスト")

    def test_preview_expiration(self):
        self.rc.write_text("old")
        stamp = self.backup()
        self.rc.write_text("new")
        code = self.preview(stamp)
        self.rc.write_text("edited")
        self.cli("restore.sh", "--id", stamp, "--confirm", code, fail=True)
        self.cli("restore.sh", "--id", stamp, "--confirm", code, "--dry-run", fail=True)
        self.assertEqual(self.rc.read_text(), "edited")
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_reject_corrupt_backup_before_any_write(self):
        self.rc.write_text("old")
        (self.home / ".tmux.conf").write_text("original")
        stamp = self.backup()
        self.rc.write_text("changed")
        code = self.preview(stamp)
        (self.backups / stamp / "tmux.conf").write_text("damaged")
        self.cli("restore.sh", "--id", stamp, "--confirm", code, fail=True)
        self.assertEqual(self.rc.read_text(), "changed")

    def test_validate_id_and_paths(self):
        self.cli("restore.sh", "--id", "../../other", fail=True)
        stamp = self.backup()
        path = self.backups / stamp / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["entries"]["../other"] = snap.MISSING
        path.write_text(json.dumps(manifest))
        self.cli("restore.sh", "--id", stamp, fail=True)

    def test_block_symlinked_parent(self):
        (self.home / ".config").symlink_to(self.home)
        self.cli("backup.sh", fail=True)
        self.assertFalse(self.backups.exists())

    def test_block_unsafe_state(self):
        self.backups.mkdir(parents=True, mode=0o700)
        self.backups.parent.chmod(0o755)
        self.cli("backup.sh", fail=True)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_reject_directory_at_file(self):
        self.rc.mkdir()
        self.cli("backup.sh", fail=True)
        self.assertFalse(self.backups.exists())


if __name__ == "__main__":
    unittest.main()
