#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["yt-dlp[default]"]
# ///
"""Download the videos in your YouTube playlists, one folder per playlist.

Test: tests/python/test_backup_youtube.py
Run:  uv run tests/python/test_backup_youtube.py   (from the repo root)

    backup_youtube.py                      # list your playlists, then ask which to download
    backup_youtube.py --list               # only list them
    backup_youtube.py --all                # download every playlist without asking
    backup_youtube.py -p Music -p PLxxxx   # download these, by name or id (repeatable)
    backup_youtube.py --force              # download again, replacing local copies

Videos are saved as <state dir>/<playlist name>/<title> [<video id>].<ext>, where the state
dir is ~/.local/state/backup-youtube/ unless you pass --state-dir. A video is skipped
when its playlist's folder already has a finished file with its id, so renaming a video on
YouTube doesn't download it twice. A video in two playlists is saved in both folders.
Playlists with the same name share a folder. Renaming a playlist starts a new folder.

Requirements: uv, ffmpeg (to join video and audio), and deno or node (YouTube needs a
JavaScript runtime). yt-dlp is installed by uv. YouTube changes often, so if downloads
start failing, update it: `uv run --upgrade --script backup_youtube.py`.

Sign-in
-------
Listing your playlists needs your YouTube cookies. Either:

  - Export youtube.com cookies in Netscape format with a browser extension, and save them
    to ~/.config/backup-youtube/cookies.txt (or pass --cookies FILE). Export from a private
    window and then close it, so the browser doesn't replace the cookies you exported.
  - Or, if you're signed in to YouTube in a browser on this machine, pass
    --cookies-from-browser firefox (or chrome, chromium, brave, ...).

The cookie file is a full sign-in to your Google account: `chmod 600` it. YouTube may
restrict accounts that download a lot while signed in.
"""

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
DEFAULT_COOKIES = XDG_CONFIG_HOME / "backup-youtube" / "cookies.txt"
XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
DEFAULT_STATE_DIR = XDG_STATE_HOME / "backup-youtube"

PLAYLISTS_URL = "https://www.youtube.com/feed/playlists"
PLAYLIST_URL = "https://www.youtube.com/playlist?list="
VIDEO_URL = "https://www.youtube.com/watch?v="
# These don't always appear on the playlists page.
BUILTIN_PLAYLISTS = {"LL": "Liked videos", "WL": "Watch later"}
UNAVAILABLE_TITLES = {"[Deleted video]", "[Private video]"}
MEDIA_EXTENSIONS = {"mp4", "mkv", "webm", "mov", "flv", "3gp", "m4a", "mp3", "opus", "ogg"}
MAX_FOLDER_BYTES = 200


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class Playlist:
    id: str
    title: str


@dataclass(frozen=True)
class Video:
    id: str
    title: str


def ytdlp_command(auth_args: list[str]) -> list[str]:
    # --ignore-config: the user's own yt-dlp config could change filenames or skip videos.
    return [
        sys.executable, "-m", "yt_dlp", "--ignore-config",
        "--js-runtimes", "deno", "--js-runtimes", "node",
        *auth_args,
    ]  # fmt: skip


def fetch_entries(ytdlp: list[str], url: str) -> list[dict]:
    """The entries of a playlist-like page, without downloading anything."""
    result = subprocess.run(
        [*ytdlp, "--flat-playlist", "--dump-single-json", url],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:  # yt-dlp has already printed why, on stderr
        raise BackupError(f"yt-dlp could not read {url}")
    return [e for e in json.loads(result.stdout).get("entries") or [] if e]


def list_playlists(ytdlp: list[str]) -> list[Playlist]:
    playlists = {}
    for entry in fetch_entries(ytdlp, PLAYLISTS_URL):
        query = urllib.parse.urlparse(entry.get("url") or "").query
        playlist_id = urllib.parse.parse_qs(query).get("list", [entry.get("id")])[0]
        if playlist_id:
            playlists[playlist_id] = Playlist(playlist_id, entry.get("title") or playlist_id)
    if not playlists:
        raise BackupError("No playlists found. Are the cookies from a signed-in YouTube session?")
    for playlist_id, title in BUILTIN_PLAYLISTS.items():
        playlists.setdefault(playlist_id, Playlist(playlist_id, title))
    return list(playlists.values())


def list_videos(ytdlp: list[str], playlist: Playlist) -> list[Video]:
    entries = fetch_entries(ytdlp, PLAYLIST_URL + playlist.id)
    videos = {e["id"]: Video(e["id"], e.get("title") or e["id"]) for e in entries if e.get("id")}
    return list(videos.values())


def parse_selection(text: str, count: int) -> list[int]:
    """Turn "1,3-5" or "all" into zero-based indexes."""
    if text.strip().lower() == "all":
        return list(range(count))
    chosen = {}
    for part in filter(None, re.split(r"[,\s]+", text.strip())):
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        first, last = (int(match[1]), int(match[2] or match[1])) if match else (0, 0)
        if not 1 <= first <= last <= count:
            raise ValueError(f"'{part}' is not a number or range from 1 to {count}")
        chosen.update(dict.fromkeys(range(first - 1, last)))
    return list(chosen)


def print_playlists(playlists: list[Playlist]) -> None:
    for number, playlist in enumerate(playlists, 1):
        print(f"{number:3}. {playlist.title}  ({playlist.id})")


def prompt_selection(playlists: list[Playlist]) -> list[Playlist]:
    print_playlists(playlists)
    while True:
        try:
            text = input('Playlists to download (e.g. 1,3-5 or "all"; Enter to quit): ')
        except EOFError:
            return []
        try:
            return [playlists[i] for i in parse_selection(text, len(playlists))]
        except ValueError as e:
            print(e)


def match_playlists(playlists: list[Playlist], wanted: list[str]) -> list[Playlist]:
    chosen = {}
    for name in wanted:
        matches = [p for p in playlists if p.id == name]
        matches = matches or [p for p in playlists if p.title.casefold() == name.casefold()]
        if not matches:
            raise BackupError(f"No playlist named '{name}'. Run with --list to see them.")
        chosen.update({p.id: p for p in matches})
    return list(chosen.values())


def folder_name(playlist: Playlist) -> str:
    """The playlist's title, made safe to use as a single folder name."""
    name = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", playlist.title)
    name = name.encode()[:MAX_FOLDER_BYTES].decode(errors="ignore")
    return name.strip(" .") or playlist.id


def local_copy(folder: Path, video_id: str) -> Path | None:
    """A finished download of this video. Partial and not yet merged files don't count."""
    if not folder.is_dir():
        return None
    marker = f"[{video_id}]"
    for path in folder.iterdir():
        stem, _, extension = path.name.rpartition(".")
        if stem.endswith(marker) and extension.lower() in MEDIA_EXTENSIONS and path.is_file():
            return path
    return None


def download_video(ytdlp: list[str], video: Video, folder: Path, force: bool) -> bool:
    command = [
        *ytdlp,
        "--no-playlist",
        "--paths", str(folder),
        "--output", "%(title).150B [%(id)s].%(ext)s",
    ]  # fmt: skip
    if force:
        command.append("--force-overwrites")
    return subprocess.run([*command, VIDEO_URL + video.id], check=False).returncode == 0


def backup_playlist(
    ytdlp: list[str], playlist: Playlist, dest: Path, force: bool
) -> tuple[int, int, int]:
    """Download what's missing. Returns counts of (downloaded, skipped, failed)."""
    folder = dest / folder_name(playlist)
    videos = list_videos(ytdlp, playlist)
    logger.info("%s: %d videos -> %s", playlist.title, len(videos), folder)
    downloaded = skipped = failed = 0
    for number, video in enumerate(videos, 1):
        if not force and local_copy(folder, video.id):
            skipped += 1
        elif video.title in UNAVAILABLE_TITLES:
            logger.warning("Unavailable on YouTube: %s %s", video.title, video.id)
        else:
            logger.info("[%d/%d] %s", number, len(videos), video.title)
            folder.mkdir(parents=True, exist_ok=True)
            if download_video(ytdlp, video, folder, force):
                downloaded += 1
            else:
                logger.error("Failed: %s (%s%s)", video.title, VIDEO_URL, video.id)
                failed += 1
    return downloaded, skipped, failed


def check_tools() -> None:
    if not shutil.which("ffmpeg"):
        raise BackupError("ffmpeg is not installed. Without it, videos download in low quality.")
    if not (shutil.which("deno") or shutil.which("node")):
        raise BackupError("Install deno or node: yt-dlp needs one to download from YouTube.")


def auth_arguments(cookies: Path | None, browser: str | None) -> list[str]:
    if browser:
        return ["--cookies-from-browser", browser]
    path = (cookies or DEFAULT_COOKIES).expanduser()
    if not path.is_file():
        raise BackupError(
            f"No cookie file at {path}. Export your YouTube cookies there, or use "
            "--cookies-from-browser (see Sign-in at the top of this script)."
        )
    return ["--cookies", str(path)]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download your YouTube playlists with yt-dlp.")
    parser.add_argument(
        "--state-dir", type=Path, default=DEFAULT_STATE_DIR, help=f"default: {DEFAULT_STATE_DIR}"
    )
    parser.add_argument(
        "-f", "--force", action="store_true", help="download again over local copies"
    )
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--list", action="store_true", help="list your playlists and exit")
    what.add_argument("--all", action="store_true", help="download every playlist")
    what.add_argument("-p", "--playlist", action="append", metavar="NAME_OR_ID", help="repeatable")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--cookies", type=Path, help=f"default: {DEFAULT_COOKIES}")
    auth.add_argument("--cookies-from-browser", metavar="BROWSER")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    ytdlp = ytdlp_command(auth_arguments(args.cookies, args.cookies_from_browser))
    if not args.list:
        check_tools()
    playlists = list_playlists(ytdlp)
    if args.list:
        print_playlists(playlists)
        return 0
    if args.all:
        chosen = playlists
    elif args.playlist:
        chosen = match_playlists(playlists, args.playlist)
    else:
        chosen = prompt_selection(playlists)

    totals = [0, 0, 0]
    unreadable = []
    for playlist in chosen:
        try:
            counts = backup_playlist(ytdlp, playlist, args.state_dir.expanduser(), args.force)
        except BackupError as e:
            logger.error("%s: %s", playlist.title, e)
            unreadable.append(playlist.title)
            continue
        totals = [total + count for total, count in zip(totals, counts)]
    logger.info("Downloaded %d, already had %d, failed %d", *totals)
    if unreadable:
        logger.error("Could not read: %s", ", ".join(unreadable))
    return 1 if totals[2] or unreadable else 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s [ %(levelname)-8s ] %(message)s")
    try:
        return run(args)
    except BackupError as e:
        logger.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
