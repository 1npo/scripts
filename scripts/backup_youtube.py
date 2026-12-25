#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["yt-dlp[default]"]
# ///
"""Download the public videos in your YouTube playlists, one folder per playlist.

Test: tests/python/test_backup_youtube.py
Run:  uv run tests/python/test_backup_youtube.py   (from the repo root)

    backup_youtube.py --auth               # sign in to Google once
    backup_youtube.py                      # list your playlists, then ask which to download
    backup_youtube.py --list               # only list them
    backup_youtube.py --all                # download every playlist without asking
    backup_youtube.py -p Music -p PLxxxx   # download these, by name or id (repeatable)
    backup_youtube.py --force              # download again, replacing local copies

The YouTube Data API, with read-only access, gets your playlists and the links of the
videos in them. yt-dlp then downloads those videos signed out: it gets no cookies, token
or anything else tied to your account. So only public and unlisted videos are downloaded.
Private and deleted ones are reported and skipped. Watch later isn't available in the API.

Videos are saved as <state dir>/<playlist name>/<title> [<video id>].<ext>, where the state
dir is ~/.local/state/backup-youtube/ unless you pass --state-dir. A video is skipped
when its playlist's folder already has a finished file with its id, so renaming a video on
YouTube doesn't download it twice. A video in two playlists is saved in both folders.
Playlists with the same name share a folder. Renaming a playlist starts a new folder.

Requirements: uv, ffmpeg (to join video and audio), deno or node (YouTube needs a
JavaScript runtime) and pass. yt-dlp is installed by uv. YouTube changes often, so if
downloads start failing, update it: `uv run --upgrade --script backup_youtube.py`.

Sign-in
-------
You need an OAuth client of type "Desktop app", in a Google Cloud project with the
YouTube Data API v3 enabled (docs/google-backups.md). Its downloaded JSON file is read from
`pass show gcp/backup-scripts.json`, or from --credentials. `--auth` saves the refresh
token to the pass entry backup-youtube/refresh-token.
"""

import argparse
import base64
import hashlib
import http.client
import http.server
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import typing as t
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
DEFAULT_STATE_DIR = XDG_STATE_HOME / "backup-youtube"

DEFAULT_CREDENTIALS = "pass:gcp/backup-scripts.json"
TOKEN_ENTRY = "backup-youtube/refresh-token"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/youtube/v3"
SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
HTTP_TIMEOUT_SECONDS = 60
HTTP_ATTEMPTS = 6
AUTH_TIMEOUT_SECONDS = 600
PASS_TIMEOUT_SECONDS = 30
VIDEO_URL = "https://www.youtube.com/watch?v="
DOWNLOADABLE = {"public", "unlisted"}  # what can be downloaded signed out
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
    privacy: str = "public"


def ytdlp_command() -> list[str]:
    # --ignore-config: the user's own yt-dlp config could change filenames or skip videos.
    return [
        sys.executable, "-m", "yt_dlp", "--ignore-config",
        "--js-runtimes", "deno", "--js-runtimes", "node",
        "-t", "sleep",  # pauses between requests: YouTube limits signed-out downloads
    ]  # fmt: skip


def run_pass(args: list[str], stdin: str | None = None) -> str:
    command = f"pass {' '.join(args)}"
    try:
        proc = subprocess.run(
            ["pass", *args],
            capture_output=True,
            text=True,
            input=stdin,
            timeout=PASS_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        raise BackupError("`pass` is not installed") from None
    except subprocess.TimeoutExpired:
        raise BackupError(f"`{command}` timed out. Is gpg-agent unlocked?") from None
    if proc.returncode != 0:
        raise BackupError(f"`{command}` failed: {proc.stderr.strip()}")
    return proc.stdout


def read_client(credentials: str) -> tuple[str, str]:
    """The client id and secret in the JSON file downloaded for a Desktop app client."""
    if credentials.startswith("pass:"):
        text = run_pass(["show", credentials.removeprefix("pass:")])
    else:
        try:
            text = Path(credentials).expanduser().read_text()
        except (OSError, UnicodeDecodeError) as e:
            raise BackupError(f"Can't read {credentials}: {e}") from e
    try:
        client = json.loads(text)["installed"]
        return client["client_id"], client["client_secret"]
    except (ValueError, KeyError, TypeError):
        # The content isn't quoted: it holds the client secret.
        raise BackupError(
            f'{credentials} isn\'t the JSON file of an OAuth client of type "Desktop app"'
        ) from None


def post_token(params: dict[str, str]) -> dict[str, t.Any]:
    """Call Google's token endpoint."""
    request = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(params).encode())
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {}
        error = body.get("error", f"HTTP {e.code}")
        hint = ""
        if error == "invalid_grant":
            hint = ". The sign-in expired or was revoked: run `backup_youtube.py --auth` again"
        raise BackupError(
            f"Google sign-in failed: {error} {body.get('error_description', '')}".rstrip(" .")
            + hint
        ) from None
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise BackupError(f"Can't reach Google to sign in: {e}") from e


def get_access_token(credentials: str) -> str:
    client_id, client_secret = read_client(credentials)
    lines = run_pass(["show", TOKEN_ENTRY]).splitlines()
    return post_token(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": lines[0] if lines else "",
            "grant_type": "refresh_token",
        }
    )["access_token"]


def make_auth_url(client_id: str, redirect_uri: str, verifier: str, state: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return f"{AUTH_URL}?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",  # always issue a refresh token, even if one exists
        }
    )


class RedirectServer(http.server.HTTPServer):
    """Receives the browser redirect that ends the sign-in."""

    def __init__(self, port: int, state: str):
        super().__init__(("127.0.0.1", port), RedirectHandler)
        self.state = state
        self.code: str | None = None
        self.error: str | None = None

    def wait(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while self.code is None and self.error is None:
            self.timeout = deadline - time.monotonic()
            if self.timeout <= 0:
                raise BackupError("Timed out waiting for the Google sign-in")
            self.handle_request()
        if self.code is None:
            raise BackupError(f"Google sign-in was refused: {self.error}")
        return self.code


class RedirectHandler(http.server.BaseHTTPRequestHandler):
    server: RedirectServer
    timeout = 10  # don't let an idle connection block the sign-in

    def do_GET(self) -> None:
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        if not secrets.compare_digest(
            query.get("state", "").encode(), self.server.state.encode()
        ) or not ("code" in query or "error" in query):
            self.send_error(404)  # a favicon request, or not from our sign-in
            return
        self.server.code = query.get("code")
        self.server.error = query.get("error")
        text = "Signed in." if self.server.code else "Sign-in failed."
        body = f"{text} You can close this tab and go back to the terminal.\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: t.Any) -> None:
        pass  # the request line contains the authorization code


def sign_in(credentials: str, port: int) -> None:
    client_id, client_secret = read_client(credentials)
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    try:
        server = RedirectServer(port, state)
    except OSError as e:
        raise BackupError(f"Can't listen on port {port}: {e}") from e
    with server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}"
        url = make_auth_url(client_id, redirect_uri, verifier, state)
        print(f"Sign in with the account that has your playlists:\n\n{url}\n", flush=True)
        webbrowser.open(url)
        code = server.wait(AUTH_TIMEOUT_SECONDS)
    token = post_token(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
    ).get("refresh_token")
    if not token:
        raise BackupError("Google didn't return a refresh token")
    run_pass(["insert", "--multiline", "--force", TOKEN_ENTRY], stdin=token + "\n")
    logger.info("Signed in. Saved the refresh token to pass entry '%s'", TOKEN_ENTRY)


class YouTubeApi:
    def __init__(self, access_token: str):
        self._token = access_token

    def get(self, path: str, **params: str) -> dict[str, t.Any]:
        """GET one page, retrying rate limits, server errors and network failures."""
        url = f"{API_URL}/{path}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}"})
        for attempt in range(1, HTTP_ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                try:
                    message = json.loads(e.read())["error"]["message"]
                except (OSError, ValueError, KeyError, TypeError):
                    message = e.reason
                problem = f"YouTube API error {e.code}: {message}"
                if e.code != 429 and e.code < 500:
                    raise BackupError(problem) from None
            except (OSError, http.client.HTTPException, ValueError) as e:
                problem = str(e)
            if attempt < HTTP_ATTEMPTS:
                logger.warning("%s; retrying", problem)
                time.sleep(2 ** (attempt - 1))
        raise BackupError(f"YouTube API failed {HTTP_ATTEMPTS} times: {problem}")

    def get_all(self, path: str, **params: str) -> list[dict]:
        """Every item from every page."""
        items: list[dict] = []
        while True:
            page = self.get(path, maxResults="50", **params)
            items += page.get("items", [])
            if not page.get("nextPageToken"):
                return items
            params["pageToken"] = page["nextPageToken"]


def list_playlists(api: YouTubeApi) -> list[Playlist]:
    """The playlists you made, plus your liked videos."""
    playlists = [
        Playlist(item["id"], item["snippet"]["title"])
        for item in api.get_all("playlists", part="snippet", mine="true")
    ]
    for channel in api.get_all("channels", part="contentDetails", mine="true"):
        likes = channel["contentDetails"]["relatedPlaylists"].get("likes")
        if likes:
            playlists.append(Playlist(likes, "Liked videos"))
    if not playlists:
        raise BackupError("No playlists found. Did you sign in with the right account or channel?")
    return playlists


def list_videos(api: YouTubeApi, playlist: Playlist) -> list[Video]:
    videos = {}
    for item in api.get_all("playlistItems", part="snippet,status", playlistId=playlist.id):
        video_id = item["snippet"]["resourceId"]["videoId"]
        privacy = item.get("status", {}).get("privacyStatus", "")
        videos[video_id] = Video(video_id, item["snippet"].get("title") or video_id, privacy)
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
    api: YouTubeApi, ytdlp: list[str], playlist: Playlist, dest: Path, force: bool
) -> tuple[int, int, int]:
    """Download what's missing. Returns counts of (downloaded, skipped, failed)."""
    folder = dest / folder_name(playlist)
    videos = list_videos(api, playlist)
    logger.info("%s: %d videos -> %s", playlist.title, len(videos), folder)
    downloaded = skipped = failed = 0
    for number, video in enumerate(videos, 1):
        if not force and local_copy(folder, video.id):
            skipped += 1
        elif video.privacy not in DOWNLOADABLE:
            logger.warning("Not public, skipped: %s %s", video.title, video.id)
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download the public videos in your YouTube playlists."
    )
    parser.add_argument(
        "--state-dir", type=Path, default=DEFAULT_STATE_DIR, help=f"default: {DEFAULT_STATE_DIR}"
    )
    parser.add_argument(
        "-f", "--force", action="store_true", help="download again over local copies"
    )
    what = parser.add_mutually_exclusive_group()
    what.add_argument("--auth", action="store_true", help="sign in to Google and exit")
    what.add_argument("--list", action="store_true", help="list your playlists and exit")
    what.add_argument("--all", action="store_true", help="download every playlist")
    what.add_argument("-p", "--playlist", action="append", metavar="NAME_OR_ID", help="repeatable")
    parser.add_argument(
        "--credentials",
        default=DEFAULT_CREDENTIALS,
        help=f"OAuth client JSON: a file or pass:<entry> (default: {DEFAULT_CREDENTIALS})",
    )
    parser.add_argument("--port", type=int, default=0, help="local port for --auth (default: any)")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    if args.auth:
        sign_in(args.credentials, args.port)
        return 0
    if not args.list:
        check_tools()
    ytdlp = ytdlp_command()
    api = YouTubeApi(get_access_token(args.credentials))
    playlists = list_playlists(api)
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
            counts = backup_playlist(api, ytdlp, playlist, args.state_dir.expanduser(), args.force)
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
