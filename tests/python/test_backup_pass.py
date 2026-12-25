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


def make_store(folder, name=".password-store"):
    store = Path(folder) / name
    (store / "dir").mkdir(parents=True)
    (store / ".git").mkdir()
    (store / ".gpg-id").write_text("ABC\n")
    (store / "dir" / "a.gpg").write_bytes(b"cipher")
    (store / ".git" / "HEAD").write_text("ref\n")
    return store


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.store = make_store(self.tmp)

    def item_with(self, *filenames):
        attachments = [{"id": name, "fileName": name} for name in filenames]
        return {"id": "item", "attachments": attachments}

    def vault(self, item):
        vault = mock.Mock()
        vault.find_item.return_value = item
        return vault


class TestStore(StoreTest):
    def test_folder_without_gpg_id_is_rejected(self):
        with self.assertRaises(bp.BackupError):
            bp.check_store(self.tmp)

    def test_hash_follows_store_files_but_not_git(self):
        before = bp.store_hash(self.store)

        (self.store / ".git" / "HEAD").write_text("other\n")
        self.assertEqual(bp.store_hash(self.store), before)

        (self.store / "dir" / "a.gpg").rename(self.store / "dir" / "b.gpg")
        self.assertNotEqual(bp.store_hash(self.store), before)

    def test_archive_holds_the_whole_store(self):
        target = self.tmp / "out.tar.gz"

        bp.write_archive(self.store, target)

        with tarfile.open(target) as archive:
            names = set(archive.getnames())
        self.assertLessEqual({".gpg-id", ".git/HEAD", "dir/a.gpg"}, names)

    def test_stores_with_the_same_name_are_rejected(self):
        with self.assertRaises(bp.BackupError):
            bp.named_stores([Path("/x/.password-store"), Path("/y/.password-store")], None)


class TestBackupStore(StoreTest):
    def filename(self, day, digest="0" * 16):
        return f"personal-202601{day:02}-000000-{digest}.tar.gz"

    def run_backup(self, vault, keep=2, dry_run=False):
        bp.backup_store(vault, "personal", self.store, keep, dry_run)

    def test_unchanged_store_is_not_uploaded(self):
        vault = self.vault(self.item_with(self.filename(1, bp.store_hash(self.store))))

        self.run_backup(vault)

        vault.attach.assert_not_called()

    def test_old_archives_are_deleted_and_other_files_kept(self):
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
            vault.delete_attachment.assert_not_called()

    def test_dry_run_writes_nothing(self):
        vault = self.vault(None)

        self.run_backup(vault, dry_run=True)

        self.assertEqual([call[0] for call in vault.method_calls], ["find_item"])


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
