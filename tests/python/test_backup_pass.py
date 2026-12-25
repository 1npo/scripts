#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_pass.py. Run from the repo root: uv run tests/python/test_backup_pass.py

bw is never called, and the filesystem is only a temporary folder.
"""

import importlib.util
import logging
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_pass.py"
spec = importlib.util.spec_from_file_location("backup_pass", SCRIPT)
bp = importlib.util.module_from_spec(spec)
sys.modules["backup_pass"] = bp
spec.loader.exec_module(bp)


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = self.tmp / "store"
        (self.store / "dir").mkdir(parents=True)
        (self.store / ".git").mkdir()
        (self.store / ".gpg-id").write_text("KEY # comment\n")
        (self.store / "dir" / "a.gpg").write_bytes(b"cipher")
        self.plain = {"dir/a": b"secret\n"}
        self.patch("memory_dir", return_value=str(self.tmp))
        self.patch("run_pass", side_effect=self.fake_pass)

    def patch(self, name, **kwargs):
        patcher = mock.patch.object(bp, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def fake_pass(self, args, store, stdin=None):
        entry = args[-1]
        if args[0] == "show":
            return self.plain[entry]
        (store / f"{entry}.gpg").parent.mkdir(parents=True, exist_ok=True)
        (store / f"{entry}.gpg").write_bytes(b"enc:" + stdin)
        return b""

    def item_with(self, *filenames):
        attachments = [{"id": name, "fileName": name} for name in filenames]
        return {"id": "item", "attachments": attachments}

    def filename(self, day, digest="0" * 16):
        return f"pc-202601{day:02}-000000-{digest}.tar.gz"

    def vault(self, item):
        vault = mock.Mock()
        vault.stores.return_value = {"pc": item} if item else {}
        vault.download.side_effect = lambda item, attachment, path: path.write_bytes(
            bp.make_archive(self.store, list(self.plain))
        )
        return vault


class TestArchive(StoreTest):
    def test_archive_holds_the_decrypted_entries(self):
        path = self.tmp / "a.tar.gz"
        path.write_bytes(bp.make_archive(self.store, ["dir/a"]))

        self.assertEqual(bp.read_archive(path), self.plain)

    def test_path_outside_the_store_is_rejected(self):
        path = self.tmp / "a.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            archive.addfile(tarfile.TarInfo("../evil.txt"))

        with self.assertRaises(bp.BackupError):
            bp.read_archive(path)


class TestBackup(StoreTest):
    def run_backup(self, vault, dry_run=False):
        bp.backup(vault, "pc", self.store, 2, dry_run)

    def test_unchanged_store_is_not_uploaded(self):
        digest = bp.store_hash(self.store, ["dir/a"])
        vault = self.vault(self.item_with(self.filename(1, digest)))

        self.run_backup(vault)

        vault.attach.assert_not_called()

    def test_old_versions_are_deleted_and_other_files_kept(self):
        item = self.item_with(self.filename(2), "mine.txt", self.filename(1))
        vault = self.vault(item)

        self.run_backup(vault)

        vault.attach.assert_called_once()
        vault.delete_attachment.assert_called_once_with(item, item["attachments"][2])

    def test_failed_upload_removes_only_a_new_item(self):
        for existing in [None, self.item_with()]:
            vault = self.vault(existing)
            vault.attach.side_effect = bp.BackupError("Premium status is required")

            with self.assertRaises(bp.BackupError):
                self.run_backup(vault)

            self.assertEqual(vault.delete_item.call_count, int(existing is None))

    def test_entry_that_cannot_be_decrypted_uploads_nothing(self):
        vault = self.vault(None)
        bp.run_pass.side_effect = bp.BackupError("decryption failed")

        with self.assertRaises(bp.BackupError):
            self.run_backup(vault)

        self.assertEqual([call[0] for call in vault.method_calls], ["stores"])

    def test_dry_run_decrypts_and_writes_nothing(self):
        vault = self.vault(None)

        self.run_backup(vault, dry_run=True)

        bp.run_pass.assert_not_called()
        self.assertEqual([call[0] for call in vault.method_calls], ["stores"])


class TestRestore(StoreTest):
    def run_restore(self, target, force=False, version=None):
        vault = self.vault(self.item_with(self.filename(1), self.filename(2)))
        bp.restore(vault, "pc", target, version, ["MINE"], force)
        return vault

    def test_store_is_created_with_the_given_key(self):
        target = self.tmp / "new"

        vault = self.run_restore(target)

        self.assertEqual((target / ".gpg-id").read_text(), "MINE\n")
        self.assertEqual((target / "dir" / "a.gpg").read_bytes(), b"enc:secret\n")
        self.assertEqual(vault.download.call_args.args[1]["fileName"], self.filename(2))

    def test_older_version_can_be_chosen(self):
        vault = self.run_restore(self.tmp / "new", version="20260101-000000")

        self.assertEqual(vault.download.call_args.args[1]["fileName"], self.filename(1))

    def test_existing_store_needs_force_and_is_moved_aside(self):
        with self.assertRaises(bp.BackupError):
            self.run_restore(self.store)
        self.patch("commit_restore")

        self.run_restore(self.store, force=True)

        [aside] = self.tmp.glob("store.bak-*")
        self.assertEqual((aside / "dir" / "a.gpg").read_bytes(), b"cipher")
        self.assertTrue((self.store / ".git").is_dir())

    def test_failed_encryption_leaves_the_store_alone(self):
        def fail_insert(args, store, stdin=None):
            if args[0] == "insert":
                raise bp.BackupError("no public key")
            return self.fake_pass(args, store)

        bp.run_pass.side_effect = fail_insert

        with self.assertRaises(bp.BackupError):
            self.run_restore(self.store, force=True)

        self.assertEqual((self.store / "dir" / "a.gpg").read_bytes(), b"cipher")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["store"])


class TestBitwarden(unittest.TestCase):
    def test_logged_out_raises_backup_error(self):
        vault = bp.Bitwarden()
        status = '{"status": "unauthenticated"}'

        with (
            mock.patch.object(vault, "run", return_value=status),
            self.assertRaises(bp.BackupError),
        ):
            vault.unlock()


if __name__ == "__main__":
    unittest.main()
