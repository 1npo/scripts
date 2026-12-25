#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_pass.py. Run from the repo root: uv run tests/python/test_backup_pass.py

pass and bw are never called, and the filesystem is only a temporary folder.
"""

import base64
import importlib.util
import json
import logging
import subprocess
import sys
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


def item_for(note, **changes):
    item = {"id": note.name, "name": note.name, "notes": note.text, "fields": note.fields()}
    return {**item, **changes}


class TestListEntries(unittest.TestCase):
    def test_only_gpg_files_outside_hidden_folders_are_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)
            for name in ["a.gpg", "dir/b.json.gpg", ".git/c.gpg", ".gpg-id", "notes.txt"]:
                (store / name).parent.mkdir(exist_ok=True)
                (store / name).touch()

            self.assertEqual(bp.list_entries(store), ["a", "dir/b.json"])


class TestMakeNotes(unittest.TestCase):
    def test_long_entry_is_split_without_cutting_characters(self):
        text = "é" * bp.NOTE_BYTES

        notes = bp.make_notes("long", text.encode())

        self.assertEqual("".join(note.text for note in notes), text)
        self.assertTrue(all(len(note.text.encode()) <= bp.NOTE_BYTES for note in notes))
        self.assertEqual(notes[0].name, "long (part 1 of 2)")

    def test_binary_entry_is_saved_as_base64(self):
        [note] = bp.make_notes("bin", b"\xff\x00")

        self.assertEqual(note.encoding, "base64")
        self.assertEqual(base64.b64decode(note.text), b"\xff\x00")


class TestMakePlan(unittest.TestCase):
    def setUp(self):
        [self.note] = bp.make_notes("a", b"secret\n")

    def plan(self, items, entries=("a",), prune=False):
        return bp.make_plan([self.note], items, list(entries), prune)

    def test_new_entry_is_created(self):
        self.assertEqual(self.plan([]).create, [self.note])

    def test_matching_note_is_unchanged_even_if_trimmed(self):
        plan = self.plan([item_for(self.note, notes="secret")])

        self.assertEqual((plan.unchanged, plan.create, plan.update), (1, [], []))

    def test_changed_entry_updates_its_note(self):
        [old] = bp.make_notes("a", b"old\n")
        item = item_for(old)

        self.assertEqual(self.plan([item]).update, [(item, self.note)])

    def test_note_edited_in_bitwarden_is_updated(self):
        item = item_for(self.note, notes="edited")

        self.assertEqual(self.plan([item]).update, [(item, self.note)])

    def test_other_items_are_never_touched(self):
        mine = {"id": "1", "name": "a", "notes": "x", "fields": None}

        plan = self.plan([mine], prune=True)

        self.assertEqual((plan.update, plan.trash), ([], []))

    def test_removed_entry_is_trashed_only_with_prune(self):
        [gone] = bp.make_notes("gone", b"x")
        item = item_for(gone)

        self.assertEqual(self.plan([item]).orphans, [item])
        self.assertEqual(self.plan([item]).trash, [])
        self.assertEqual(self.plan([item], prune=True).trash, [item])

    def test_unreadable_entry_is_not_pruned(self):
        [locked] = bp.make_notes("locked", b"x")

        plan = self.plan([item_for(locked)], entries=("a", "locked"), prune=True)

        self.assertEqual(plan.trash, [])

    def test_leftover_part_and_duplicate_are_trashed(self):
        leftover = bp.Note("a", 2, 2, "tail", "old", "utf-8")
        items = [item_for(self.note), item_for(self.note, id="dup"), item_for(leftover)]

        plan = self.plan(items)

        self.assertEqual([item["id"] for item in plan.trash], [leftover.name, "dup"])


class TestBitwarden(unittest.TestCase):
    def test_secret_is_sent_on_stdin_not_as_an_argument(self):
        [note] = bp.make_notes("a", b"hunter2")
        done = subprocess.CompletedProcess([], 0, "{}", "")

        with mock.patch.object(bp.subprocess, "run", return_value=done) as run:
            bp.Bitwarden().create(note, "folder")

        command, sent = run.call_args.args[0], run.call_args.kwargs["input"]
        self.assertEqual(command, ["bw", "create", "item", "--nointeraction"])
        self.assertEqual(json.loads(base64.b64decode(sent))["notes"], "hunter2")

    def test_logged_out_raises_backup_error(self):
        vault = bp.Bitwarden()
        status = '{"status": "unauthenticated"}'

        with mock.patch.object(vault, "run", return_value=status), self.assertRaises(bp.BackupError):
            vault.unlock()


class TestBackup(unittest.TestCase):
    def test_dry_run_writes_nothing_and_locks(self):
        vault = mock.Mock()
        vault.items.return_value = []

        with (
            mock.patch.object(bp, "list_entries", return_value=["a"]),
            mock.patch.object(bp, "read_entry", return_value=b"x"),
        ):
            code = bp.backup(vault, "pass", prune=True, dry_run=True)

        self.assertEqual(code, 0)
        vault.create.assert_not_called()
        vault.folder_id.assert_not_called()
        vault.lock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
