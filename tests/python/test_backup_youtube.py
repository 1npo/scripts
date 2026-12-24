#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_youtube.py. Run from the repo root: uv run tests/python/test_backup_youtube.py

yt-dlp is never run and the filesystem is only a temporary folder.
"""

import importlib.util
import json
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_youtube.py"
spec = importlib.util.spec_from_file_location("backup_youtube", SCRIPT)
by = importlib.util.module_from_spec(spec)
sys.modules["backup_youtube"] = by
spec.loader.exec_module(by)


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


def completed(entries, returncode=0):
    return subprocess.CompletedProcess([], returncode, json.dumps({"entries": entries}))


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)


class TestFetchEntries(unittest.TestCase):
    def test_nonzero_exit_raises_backup_error(self):
        run = mock.patch.object(by.subprocess, "run", return_value=completed([], returncode=1))

        with run, self.assertRaises(by.BackupError):
            by.fetch_entries(["yt-dlp"], "url")


class TestListPlaylists(unittest.TestCase):
    def test_entries_are_returned_with_builtin_playlists(self):
        entries = [{"url": "https://www.youtube.com/playlist?list=PL1", "title": "Music"}]
        with mock.patch.object(by.subprocess, "run", return_value=completed(entries)):
            playlists = by.list_playlists(["yt-dlp"])

        self.assertEqual([p.id for p in playlists], ["PL1", "LL", "WL"])

    def test_no_entries_raises_backup_error(self):
        run = mock.patch.object(by.subprocess, "run", return_value=completed([]))

        with run, self.assertRaises(by.BackupError):
            by.list_playlists(["yt-dlp"])


class TestParseSelection(unittest.TestCase):
    def test_numbers_and_ranges_give_unique_indexes(self):
        self.assertEqual(by.parse_selection("3, 1-3", 5), [2, 0, 1])

    def test_all_gives_every_index(self):
        self.assertEqual(by.parse_selection("ALL", 3), [0, 1, 2])

    def test_empty_gives_nothing(self):
        self.assertEqual(by.parse_selection("", 3), [])

    def test_invalid_input_raises_value_error(self):
        for text in ("0", "4", "3-1", "x"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                by.parse_selection(text, 3)


class TestMatchPlaylists(unittest.TestCase):
    def test_name_ignores_case(self):
        music = by.Playlist("PL1", "Music")

        self.assertEqual(by.match_playlists([music], ["music"]), [music])

    def test_unknown_name_raises_backup_error(self):
        with self.assertRaises(by.BackupError):
            by.match_playlists([], ["nope"])


class TestFolderName(unittest.TestCase):
    def test_path_separators_are_replaced(self):
        self.assertEqual(by.folder_name(by.Playlist("PL1", "a/b")), "a_b")

    def test_dots_only_falls_back_to_id(self):
        self.assertEqual(by.folder_name(by.Playlist("PL1", "..")), "PL1")

    def test_long_title_is_cut_to_byte_limit(self):
        name = by.folder_name(by.Playlist("PL1", "é" * 300))

        self.assertLessEqual(len(name.encode()), by.MAX_FOLDER_BYTES)


class TestLocalCopy(TempDirTest):
    def test_finished_file_is_found(self):
        path = self.folder / "Old title [abc].webm"
        path.touch()

        self.assertEqual(by.local_copy(self.folder, "abc"), path)

    def test_unfinished_files_are_ignored(self):
        for name in ("T [abc].mp4.part", "T [abc].f137.mp4", "T [abc].temp.mp4", "T [abc].jpg"):
            (self.folder / name).touch()

        self.assertIsNone(by.local_copy(self.folder, "abc"))


class TestDownloadVideo(unittest.TestCase):
    def test_force_adds_overwrite_flag(self):
        for force in (False, True):
            with self.subTest(force=force):
                with mock.patch.object(by.subprocess, "run", return_value=completed([])) as run:
                    by.download_video(["yt-dlp"], by.Video("abc", "T"), Path("x"), force)

                self.assertEqual("--force-overwrites" in run.call_args.args[0], force)


class TestBackupPlaylist(TempDirTest):
    def backup(self, force):
        videos = [by.Video("have", "A"), by.Video("new", "B"), by.Video("gone", "[Deleted video]")]
        (self.folder / "Music").mkdir()
        (self.folder / "Music" / "A [have].mp4").touch()
        with (
            mock.patch.object(by, "list_videos", return_value=videos),
            mock.patch.object(by, "download_video", return_value=True) as download,
        ):
            counts = by.backup_playlist([], by.Playlist("PL1", "Music"), self.folder, force)
        return counts, [c.args[1].id for c in download.call_args_list]

    def test_local_copy_is_skipped(self):
        counts, downloaded = self.backup(force=False)

        self.assertEqual((counts, downloaded), ((1, 1, 0), ["new"]))

    def test_force_downloads_local_copy_again(self):
        counts, downloaded = self.backup(force=True)

        self.assertEqual((counts, downloaded), ((2, 0, 0), ["have", "new"]))


if __name__ == "__main__":
    unittest.main()
