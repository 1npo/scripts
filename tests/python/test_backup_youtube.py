#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_youtube.py. Run from the repo root: uv run tests/python/test_backup_youtube.py

yt-dlp, pass and Google are never called, and the filesystem is only a temporary folder.
"""

import importlib.util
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


def completed(returncode=0, stdout=""):
    return subprocess.CompletedProcess([], returncode, stdout, "")


class FakeApi:
    def __init__(self, **items):
        self.items = items

    def get_all(self, path, **params):
        return self.items.get(path, [])


class TempDirTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)


class TestReadClient(unittest.TestCase):
    def test_non_desktop_client_raises_backup_error(self):
        run = mock.patch.object(by.subprocess, "run", return_value=completed(stdout="{}"))

        with run, self.assertRaises(by.BackupError):
            by.read_client("pass:gcp/client.json")


class TestYouTubeApiGetAll(unittest.TestCase):
    def test_every_page_is_returned(self):
        pages = [{"items": [1], "nextPageToken": "n"}, {"items": [2]}]
        api = by.YouTubeApi("token")

        with mock.patch.object(api, "get", side_effect=pages):
            items = api.get_all("playlists")

        self.assertEqual(items, [1, 2])


class TestListPlaylists(unittest.TestCase):
    def test_liked_videos_are_added(self):
        api = FakeApi(
            playlists=[{"id": "PL1", "snippet": {"title": "Music"}}],
            channels=[{"contentDetails": {"relatedPlaylists": {"likes": "LL"}}}],
        )

        playlists = by.list_playlists(api)

        self.assertEqual([p.id for p in playlists], ["PL1", "LL"])

    def test_no_playlists_raises_backup_error(self):
        with self.assertRaises(by.BackupError):
            by.list_playlists(FakeApi())


class TestListVideos(unittest.TestCase):
    def test_item_gives_id_title_and_privacy(self):
        item = {
            "snippet": {"title": "T", "resourceId": {"videoId": "abc"}},
            "status": {"privacyStatus": "unlisted"},
        }

        videos = by.list_videos(FakeApi(playlistItems=[item]), by.Playlist("PL1", "Music"))

        self.assertEqual(videos, [by.Video("abc", "T", "unlisted")])


class TestYtdlpCommand(unittest.TestCase):
    def test_command_has_no_sign_in(self):
        command = by.ytdlp_command()

        self.assertFalse([arg for arg in command if "cookies" in arg or "username" in arg])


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
                with mock.patch.object(by.subprocess, "run", return_value=completed()) as run:
                    by.download_video(["yt-dlp"], by.Video("abc", "T"), Path("x"), force)

                self.assertEqual("--force-overwrites" in run.call_args.args[0], force)


class TestBackupPlaylist(TempDirTest):
    def backup(self, force):
        videos = [by.Video("have", "A"), by.Video("new", "B"), by.Video("hidden", "C", "private")]
        (self.folder / "Music").mkdir()
        (self.folder / "Music" / "A [have].mp4").touch()
        with (
            mock.patch.object(by, "list_videos", return_value=videos),
            mock.patch.object(by, "download_video", return_value=True) as download,
        ):
            counts = by.backup_playlist(None, [], by.Playlist("PL1", "Music"), self.folder, force)
        return counts, [c.args[1].id for c in download.call_args_list]

    def test_local_copy_is_skipped(self):
        counts, downloaded = self.backup(force=False)

        self.assertEqual((counts, downloaded), ((1, 1, 0), ["new"]))

    def test_force_downloads_local_copy_again(self):
        counts, downloaded = self.backup(force=True)

        self.assertEqual((counts, downloaded), ((2, 0, 0), ["have", "new"]))


if __name__ == "__main__":
    unittest.main()
