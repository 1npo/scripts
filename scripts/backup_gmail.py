#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Encrypted backups of a whole Gmail account, uploaded to rclone/rsync/local destinations.

Test: tests/python/test_backup_gmail.py
Run:  uv run tests/python/test_backup_gmail.py   (from the repo root)

    auth            Sign in to Google once and store the refresh token
    run             Download new mail, build an encrypted archive, upload it everywhere
    folders         Show which Gmail folders would be backed up, in what order
    restore         Decrypt and unpack an archive into a folder of .mbox files
    example-config  Print a commented example config

How it works
------------
1. Mail is downloaded with the Gmail API, using read-only access (the `gmail.readonly`
   scope), into one standard .mbox file per Gmail folder. Folders are read in this order:
   INBOX, Sent Mail, every other label (Drafts included), then All Mail. Gmail labels
   overlap, so each message is stored once, in the first folder that holds it (matched
   by Gmail's own message id). Mail that is in neither INBOX nor Sent therefore lands in
   its label's folder, or in All Mail if it has no label (archived). Spam and Trash are
   skipped unless `include_spam_trash = true`. Starred, Important and the inbox
   categories are views of other folders, so they're skipped too.
2. The mbox files are kept between runs, and each run downloads only mail that isn't
   stored yet. Mail you delete from Gmail stays in the backup. (The staging folder is
   not encrypted: keep it on an encrypted disk.)
3. When there's new mail (or with `run --force`), the mbox files are streamed into a
   .tar.gz and encrypted with age or gpg. No unencrypted archive is ever written.
4. The archive is uploaded to every destination: a local folder (such as a mounted
   share), an rclone remote (Google Drive, Dropbox, S3, SFTP, and so on), or an
   rsync target. Old archives are pruned (`keep_last`) on local and rclone destinations.

Requirements: Python 3.11+, age or gpg, and rclone and/or rsync if you use them.
`pass` is needed only if the config uses "pass:<entry>" strings. Those are replaced at
runtime with the first line of `pass show <entry>` (the whole entry for `credentials`),
so the config holds no secrets.

Config:  ~/.config/backup-gmail/config.toml  (`example-config` prints one)
State:   ~/.local/state/backup-gmail/        (mbox files, state.json, archives)


SETUP
-----
1. Google's read-only access to Gmail needs your own OAuth client. (An app password
   would also work over IMAP, but it can read, send and delete mail, and this can't.)
   gcloud can't create it, so this once, open
   https://console.cloud.google.com/auth/overview/personal, create a "Desktop app"
   client in a new project, download its JSON file, and keep it in pass (or point
   `credentials` at the file itself):
       pass insert -m gcp/backup-scripts.json < client_secret_<id>.json
   Then enable the API with gcloud:
       project=$(pass show gcp/backup-scripts.json | jq -r .installed.project_id)
       gcloud services enable gmail.googleapis.com --project="$project"
   One project and client serve both backup_gmail.py and backup_gcal.py.
   Full guide: docs/google-backups.md in 1npo/scripts.
2. Create an encryption key and keep the private half OFF this machine:
       age-keygen -o gmail-backup.key     # prints the public key (age1...)
   Put the public key in `[encryption] recipients`. Anyone with the private key
   can read the archives, and without it they can never be read. For gpg, use the
   key id of a public key in your keyring instead, or set a `passphrase`.
3. Write the config, then:
       backup_gmail.py auth               # opens a browser; run once
       backup_gmail.py folders
       backup_gmail.py run --dry-run      # counts new mail, writes nothing
       backup_gmail.py run
   If Google warns that it hasn't verified the app, it's your own app, so choose
   Advanced > "Go to ...". `auth` saves the token to the `refresh_token` entry in pass,
   replacing any old one. On a machine without a browser, run `auth --port 8765`, connect
   with `ssh -L 8765:127.0.0.1:8765 <machine>`, and open the printed URL locally.
   A big mailbox takes a while to copy the first time: the script stays within
   Google's quota, about 90 messages a minute (40,000 take over 7 hours). If Google
   still limits the requests, it waits and retries. If a run fails, it saves its progress
   and exits 1; rerun it (or let the timer) to resume. No archive is made until
   every folder is complete.
4. Schedule `backup_gmail.py run` daily with a systemd user timer. For gpg
   destinations that prompt for a passphrase, use a recipient key instead.

Moving from an app password: after the first `auth`, delete `user`, `password` and `host`
from the config, add the new keys (`example-config` shows them), and revoke the old
app password at https://myaccount.google.com/apppasswords. The existing state.json and
mbox files carry over, so nothing is downloaded twice. Turn IMAP off in Gmail if
nothing else uses it.


RESTORE AND IMPORT
------------------
Decrypt and unpack (age: pass the private key; gpg: the agent asks for it):

    backup_gmail.py restore gmail-20260101-030000.tar.gz.age ./gmail --identity gmail-backup.key

That gives one .mbox file per folder, plus manifest.json. Import them into a client:

  - Thunderbird: install the ImportExportTools NG add-on, right-click Local Folders >
    "Import mbox file". Or copy the files, without the .mbox extension, into the
    Local Folders directory of your profile and restart.
  - Apple Mail: File > Import Mailboxes > "Files in mbox format".
  - Evolution: File > Import > "Berkeley Mailbox (mbox)".
  - mutt/neomutt/mailx: `mutt -f gmail/INBOX.mbox`.
  - Outlook: has no mbox import. Import into Thunderbird first, then connect both
    to the same IMAP account and drag the folders across.
  - Back into Gmail: add the Gmail account to Thunderbird by IMAP, then drag the
    imported local folders into it.
"""

import argparse
import base64
import datetime as dt
import fcntl
import hashlib
import http.client
import http.server
import io
import json
import logging
import os
import re
import secrets as pysecrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import typing as t
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
DEFAULT_CONFIG_PATH = XDG_CONFIG_HOME / "backup-gmail" / "config.toml"
DEFAULT_STATE_DIR = XDG_STATE_HOME / "backup-gmail"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
HTTP_TIMEOUT_SECONDS = 60
HTTP_ATTEMPTS = 6
# Gmail allows 6,000 quota units per user per minute. Stay a little under it.
QUOTA_UNITS_PER_MINUTE = 5400
MESSAGE_UNITS = 60  # messages.get with format=raw
LIST_UNITS = 5
LABELS_UNITS = 1
RATE_LIMIT_ATTEMPTS = 8
RATE_LIMIT_FIRST_WAIT_SECONDS = 15
RATE_LIMIT_MAX_WAIT_SECONDS = 64
AUTH_TIMEOUT_SECONDS = 600
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
LIST_PAGE_SIZE = 500  # message ids per list request (the API maximum)
STATE_SAVE_EVERY = 200  # messages between saves of state.json
PROGRESS_LOG_SECONDS = 60
STATE_VERSION = 2
# System labels by API id: (name shown, sort rank). Anything not here is a user label,
# except the ones in IGNORED_LABELS, which are views of other folders.
SYSTEM_LABELS = {"INBOX": ("INBOX", 0), "SENT": ("Sent Mail", 1), "DRAFT": ("Drafts", 2)}
SPAM_TRASH_LABELS = {"SPAM": "Spam", "TRASH": "Trash"}
IGNORED_LABELS = {"STARRED", "IMPORTANT", "UNREAD", "CHAT"}

EXAMPLE_CONFIG = """\
# backup-gmail config. Strings written as "pass:<entry>" are read from `pass` at runtime.

[gmail]
# The JSON file downloaded for an OAuth client of type "Desktop app":
# a "pass:<entry>" holding the whole file, or the file's path.
credentials = "pass:gcp/backup-scripts.json"
refresh_token = "pass:backup-gmail/refresh-token"   # `backup_gmail.py auth` writes this entry
include_spam_trash = false
# Folders to skip, by name as shown by `backup_gmail.py folders`.
exclude = []
pass_timeout_seconds = 30

[encryption]
method = "age"                  # or "gpg"
# age: public keys (age1...). gpg: key ids or email addresses in your keyring.
recipients = ["age1replacewithyourpublickey"]
# age only: a file of public keys, one per line.
# recipients_file = "~/.config/backup-gmail/recipients.txt"
# gpg only, instead of recipients: symmetric encryption with a passphrase.
# passphrase = "pass:backup-gmail/archive-passphrase"

[archive]
prefix = "gmail"                # files are named gmail-YYYYMMDD-HHMMSS.tar.gz.age
compress_level = 6
keep_last = 3                   # archives kept per destination (0 = never prune)
keep_local = false              # keep the encrypted archive in the state folder too
skip_if_unchanged = true        # no new mail since the last upload: don't make another

# One block per destination, uploaded to in this order.
[[destinations]]
name = "nas"
type = "local"
path = "/mnt/net/nas/backups/gmail"   # must already exist (so an unmounted share is caught)
# require_mount = true                # also require that it is a mount point

[[destinations]]
name = "gdrive"
type = "rclone"
remote = "gdrive:Backups/gmail"       # any `rclone listremotes` entry plus a path
# rclone_args = ["--drive-chunk-size", "64M"]

# [[destinations]]
# name = "box"
# type = "rsync"
# target = "user@host:/backups/gmail/"
# rsync_args = ["-e", "ssh -i ~/.ssh/id_backup"]   # rsync can't prune old archives
"""


class BackupError(Exception):
    """A failure that stops the current operation."""


# --------------------------------------------------------------------------------------
# Commands and secrets
# --------------------------------------------------------------------------------------


def run_cmd(
    args: list[str], timeout: float | None = None, check: bool = False, stdin: str | None = None
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. Short external calls go through here."""
    logger.debug("Running: %s", " ".join(args))
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)
    except FileNotFoundError:
        raise BackupError(f"`{args[0]}` is not installed") from None
    if check and proc.returncode != 0:
        raise BackupError(f"`{' '.join(args[:2])}` failed: {proc.stderr.strip()}")
    return proc


class Secrets:
    """Resolves "pass:<entry>" strings, once per entry per run."""

    def __init__(self, timeout: float = 30):
        self.timeout = timeout
        self._cache: dict[str, str] = {}

    def resolve(self, value: t.Any) -> t.Any:
        if not isinstance(value, str) or not value.startswith("pass:"):
            return value
        entry = value.removeprefix("pass:")
        if entry not in self._cache:
            self._cache[entry] = self._read(entry)
        return self._cache[entry]

    def document(self, value: str) -> str:
        """The whole of a "pass:<entry>" entry, or of the file at a path."""
        if value.startswith("pass:"):
            return self._show(value.removeprefix("pass:"))
        try:
            return Path(value).expanduser().read_text()
        except (OSError, UnicodeDecodeError) as e:
            raise BackupError(f"Can't read {value}: {e}") from e

    def _read(self, entry: str) -> str:
        lines = self._show(entry).splitlines()
        if not lines or not lines[0]:
            raise BackupError(f"pass entry '{entry}' is empty")
        return lines[0]

    def _show(self, entry: str) -> str:
        try:
            proc = run_cmd(["pass", "show", entry], timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise BackupError(
                f"`pass show {entry}` timed out after {self.timeout:g}s. Is gpg-agent unlocked?"
            ) from None
        if proc.returncode != 0:
            raise BackupError(f"`pass show {entry}` failed: {proc.stderr.strip()}")
        return proc.stdout


# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------


@dataclass
class Destination:
    name: str
    type: str  # local | rclone | rsync
    location: str  # path, rclone remote, or rsync target
    extra_args: list[str] = field(default_factory=list)
    require_mount: bool = False


@dataclass
class Config:
    credentials: str  # pass: reference or path of the OAuth client's JSON file
    refresh_token: str  # may be a pass: reference
    include_spam_trash: bool
    exclude: set[str]
    pass_timeout: float
    method: str  # age | gpg
    recipients: list[str]
    recipients_file: Path | None
    passphrase: str | None  # may be a pass: reference
    prefix: str
    compress_level: int
    keep_last: int
    keep_local: bool
    skip_if_unchanged: bool
    destinations: list[Destination] = field(default_factory=list)

    @property
    def extension(self) -> str:
        return f"tar.gz.{self.method}"


def load_config(path: Path) -> Config:
    if not path.exists():
        raise BackupError(f"Config not found: {path}. Run `example-config` to create one.")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    try:
        gmail = raw["gmail"]
        enc = raw["encryption"]
        archive = raw.get("archive", {})
        destinations = []
        for d in raw["destinations"]:
            kind = d["type"]
            key, extra_key = {
                "local": ("path", None),
                "rclone": ("remote", "rclone_args"),
                "rsync": ("target", "rsync_args"),
            }.get(kind, (None, None))
            if key is None:
                raise BackupError(f"Destination '{d['name']}': unknown type '{kind}'")
            destinations.append(
                Destination(
                    name=d["name"],
                    type=kind,
                    location=d[key],
                    extra_args=list(d.get(extra_key, [])) if extra_key else [],
                    require_mount=bool(d.get("require_mount", False)),
                )
            )
        config = Config(
            credentials=gmail["credentials"],
            refresh_token=gmail["refresh_token"],
            include_spam_trash=bool(gmail.get("include_spam_trash", False)),
            exclude=set(gmail.get("exclude", [])),
            pass_timeout=float(gmail.get("pass_timeout_seconds", 30)),
            method=enc["method"],
            recipients=list(enc.get("recipients", [])),
            recipients_file=Path(enc["recipients_file"]).expanduser()
            if enc.get("recipients_file")
            else None,
            passphrase=enc.get("passphrase"),
            prefix=archive.get("prefix", "gmail"),
            compress_level=int(archive.get("compress_level", 6)),
            keep_last=int(archive.get("keep_last", 3)),
            keep_local=bool(archive.get("keep_local", False)),
            skip_if_unchanged=bool(archive.get("skip_if_unchanged", True)),
            destinations=destinations,
        )
    except KeyError as e:
        raise BackupError(f"Config {path} is missing required key {e}") from None
    if config.method not in ("age", "gpg"):
        raise BackupError("[encryption] method must be 'age' or 'gpg'")
    if not (config.recipients or config.recipients_file or config.passphrase):
        raise BackupError("[encryption] needs recipients (or a passphrase, for gpg)")
    if config.passphrase and config.method != "gpg":
        raise BackupError("[encryption] passphrase only works with method = 'gpg'")
    if config.recipients_file and config.method != "age":
        raise BackupError("[encryption] recipients_file only works with method = 'age'")
    if not re.fullmatch(r"[\w.-]+", config.prefix):
        raise BackupError("[archive] prefix may contain only letters, digits, '_', '.', '-'")
    if not config.destinations:
        raise BackupError(f"Config {path} has no [[destinations]]")
    names = [d.name for d in config.destinations]
    if len(set(names)) != len(names):
        raise BackupError(f"Config {path} has duplicate destination names")
    return config


# --------------------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------------------


class State:
    """JSON file recording what has been downloaded and whether it has been archived.

    folders: {folder name: {"count"}}
    seen:    Gmail message ids already stored in some mbox file
    dirty:   mail has arrived since the last archive was uploaded everywhere
    """

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, t.Any] = {
            "version": STATE_VERSION, "folders": {}, "seen": [], "dirty": False,
        }  # fmt: skip
        if path.exists():
            self.data = {"version": 1, **json.loads(path.read_text())}  # v1 had no version key
        if self.data["version"] < STATE_VERSION:
            self._upgrade()
        self.seen: set[str] = set(self.data["seen"])

    def _upgrade(self) -> None:
        """Convert a state file written by the IMAP version of this script.

        It stored IMAP's decimal X-GM-MSGID. The API's message ids are the same numbers in
        hex, so mail that is already backed up is still recognised.
        """
        self.data["seen"] = [format(int(s), "x") for s in self.data["seen"] if s.isdigit()]
        self.data["folders"] = {
            name.removeprefix("[Gmail]/"): {"count": f.get("count", 0)}
            for name, f in self.data["folders"].items()
        }
        self.data["version"] = STATE_VERSION

    def folder(self, name: str) -> dict[str, int]:
        return self.data["folders"].setdefault(name, {"count": 0})

    def save(self) -> None:
        self.data["seen"] = sorted(self.seen)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, sort_keys=True) + "\n")
        tmp.replace(self.path)


# --------------------------------------------------------------------------------------
# Google sign-in
# --------------------------------------------------------------------------------------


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
            hint = (
                ". The sign-in expired or was revoked: run `backup_gmail.py auth` again. If this "
                'happens every week, set the OAuth app\'s status to "In production"'
            )
        raise BackupError(
            f"Google sign-in failed: {error} {body.get('error_description', '')}".rstrip(" .") + hint
        ) from None
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise BackupError(f"Can't reach Google to sign in: {e}") from e


def read_client(credentials: str, secrets: Secrets) -> tuple[str, str]:
    """The client id and secret in the JSON file downloaded for a Desktop app client."""
    text = secrets.document(credentials)
    try:
        client = json.loads(text)["installed"]
        return client["client_id"], client["client_secret"]
    except (ValueError, KeyError, TypeError):
        # The content isn't quoted: it holds the client secret.
        raise BackupError(
            f"{credentials} isn't the JSON file of an OAuth client of type \"Desktop app\""
        ) from None


def token_source(config: Config, secrets: Secrets) -> t.Callable[[], str]:
    """A function that gets a new access token. Secrets are read now, once, so a long
    run doesn't need pass (and an unlocked gpg-agent) again."""
    client_id, client_secret = read_client(config.credentials, secrets)
    params = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": secrets.resolve(config.refresh_token),
        "grant_type": "refresh_token",
    }
    return lambda: post_token(params)["access_token"]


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
        if not pysecrets.compare_digest(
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


# --------------------------------------------------------------------------------------
# Gmail folders
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Folder:
    id: str | None  # the label id, or None for All Mail (every message)
    display: str
    rank: int

    @property
    def filename(self) -> str:
        label = self.display.replace("/", " - ")
        label = re.sub(r"[\x00-\x1f\\:*?\"<>|]", "_", label).strip(". ") or "_"
        return f"{label}.mbox"


def plan_folders(labels: t.Iterable[dict], include_spam_trash: bool, exclude: set[str]) -> list[Folder]:
    """Folders to back up, in the order that decides which folder keeps each message."""
    folders = [Folder(None, "All Mail", 3)]
    for label in labels:
        label_id, name = label["id"], label["name"]
        if label_id in IGNORED_LABELS or label_id.startswith("CATEGORY_"):
            continue
        if label_id in SPAM_TRASH_LABELS:
            if not include_spam_trash:
                continue
            folders.append(Folder(label_id, SPAM_TRASH_LABELS[label_id], 2))
        elif label_id in SYSTEM_LABELS:
            folders.append(Folder(label_id, *SYSTEM_LABELS[label_id]))
        elif label.get("type") == "user":
            folders.append(Folder(label_id, name, 2))
    folders = [f for f in folders if f.display not in exclude and f.id not in exclude]
    return sorted(folders, key=lambda f: (f.rank, f.display.lower()))


# --------------------------------------------------------------------------------------
# Gmail API
# --------------------------------------------------------------------------------------


class NotFoundError(BackupError):
    pass


class GmailApi:
    def __init__(self, access_token: str, refresh: t.Callable[[], str] | None = None):
        self._token = access_token
        self._refresh = refresh  # returns a new access token; they last an hour
        self._next_request = 0.0  # time.monotonic() before which no request is sent

    def get(self, path: str, units: int, **params: str) -> dict[str, t.Any]:
        """GET one page at a pace within the quota, retrying rate limits, server errors
        and network failures. `units` is what the request costs in quota units."""
        url = f"{API_URL}/{path}?{urllib.parse.urlencode(params)}"
        failures = rate_limits = 0
        refreshed = False
        while True:
            self._pace(units)
            logger.debug("GET %s", url)
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}"})
            try:
                with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                message, reasons = self._error_details(e)
                problem = f"HTTP {e.code}: {message}"
                if e.code == 401 and self._refresh and not refreshed:
                    logger.debug("Access token expired; getting a new one")
                    self._token = self._refresh()
                    refreshed = True
                    continue
                if e.code == 429 or reasons & RATE_LIMIT_REASONS:
                    rate_limits += 1
                    if rate_limits >= RATE_LIMIT_ATTEMPTS:
                        break
                    wait = min(
                        RATE_LIMIT_FIRST_WAIT_SECONDS * 2 ** (rate_limits - 1),
                        RATE_LIMIT_MAX_WAIT_SECONDS,
                    )
                    retry_after = e.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        wait = max(wait, int(retry_after))
                    logger.warning("Gmail rate limit reached; waiting %d seconds", wait)
                    time.sleep(wait)
                    continue
                if e.code < 500:
                    kind = NotFoundError if e.code == 404 else BackupError
                    raise kind(f"Gmail API error {e.code}: {message}") from None
            except (OSError, http.client.HTTPException, ValueError) as e:
                problem = str(e)
            failures += 1
            if failures >= HTTP_ATTEMPTS:
                break
            logger.warning("%s; retrying", problem)
            time.sleep(2 ** (failures - 1))
        raise BackupError(
            f"Gmail API failed {failures + rate_limits} times: {problem}. "
            "Progress is saved; rerun to resume."
        )

    def _pace(self, units: int) -> None:
        """Wait for this request's turn, spreading quota use evenly over each minute."""
        now = time.monotonic()
        if self._next_request > now:
            time.sleep(self._next_request - now)
        self._next_request = max(now, self._next_request) + units * 60 / QUOTA_UNITS_PER_MINUTE

    @staticmethod
    def _error_details(e: urllib.error.HTTPError) -> tuple[str, set[str]]:
        try:
            error = json.loads(e.read())["error"]
            return error.get("message", e.reason), {
                d.get("reason", "") for d in error.get("errors", [])
            }
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
            return str(e.reason), set()

    def list_labels(self) -> list[dict]:
        return self.get("labels", LABELS_UNITS).get("labels", [])

    def list_ids(self, folder: Folder) -> list[str]:
        """Every message id in the folder, oldest first."""
        params = {"maxResults": str(LIST_PAGE_SIZE), "fields": "messages/id,nextPageToken"}
        if folder.id is not None:
            params["labelIds"] = folder.id
            params["includeSpamTrash"] = "true" if folder.id in SPAM_TRASH_LABELS else "false"
        ids: list[str] = []
        while True:
            page = self.get("messages", LIST_UNITS, **params)
            ids += [m["id"] for m in page.get("messages", [])]
            if not page.get("nextPageToken"):
                return sorted(ids, key=lambda i: int(i, 16))
            params["pageToken"] = page["nextPageToken"]

    def get_raw(self, message_id: str) -> tuple[bytes, time.struct_time] | None:
        """The message as sent, and when Gmail received it. None if it has been deleted."""
        try:
            msg = self.get(
                f"messages/{message_id}", MESSAGE_UNITS, format="raw", fields="raw,internalDate"
            )
        except NotFoundError:
            return None
        raw = base64.urlsafe_b64decode(msg["raw"] + "=" * (-len(msg["raw"]) % 4))
        return raw, time.gmtime(int(msg["internalDate"]) / 1000)


# --------------------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------------------

FROM_LINE_RE = re.compile(rb"^(>*From )", re.MULTILINE)


def mbox_entry(raw: bytes, received: time.struct_time | None) -> bytes:
    """One message in mboxrd format: a From_ line, the body with ">From " escaping."""
    body = FROM_LINE_RE.sub(rb">\1", raw.replace(b"\r\n", b"\n"))
    if not body.endswith(b"\n"):
        body += b"\n"
    stamp = time.strftime("%a %b %d %H:%M:%S %Y", received or time.gmtime())
    return f"From MAILER-DAEMON {stamp}\n".encode() + body + b"\n"


@dataclass
class SyncStats:
    new: int = 0
    duplicates: int = 0
    per_folder: dict[str, int] = field(default_factory=dict)


def sync_mailbox(
    api: t.Any,
    folders: list[Folder],
    state: State,
    mail_dir: Path,
    dry_run: bool = False,
    progress_seconds: float = PROGRESS_LOG_SECONDS,
) -> SyncStats:
    """Download messages not yet in the backup. Safe to interrupt: state is saved as it goes."""
    stats = SyncStats()
    seen = state.seen if not dry_run else set(state.seen)
    since_save = 0
    last_log = time.monotonic()
    if not dry_run:
        mail_dir.mkdir(parents=True, exist_ok=True)

    for folder in folders:
        ids = api.list_ids(folder)
        todo = [i for i in ids if i not in seen]
        stats.duplicates += len(ids) - len(todo)
        stats.per_folder[folder.display] = 0
        logger.info("%s: %d message(s), %d to download", folder.display, len(ids), len(todo))
        if dry_run:
            seen.update(todo)
            stats.new += len(todo)
            stats.per_folder[folder.display] = len(todo)
            continue

        fstate = state.folder(folder.display)
        out = open(mail_dir / folder.filename, "ab")
        try:
            for message_id in todo:
                got = api.get_raw(message_id)
                if got is None:
                    logger.warning("%s: message %s vanished, skipping", folder.display, message_id)
                else:
                    out.write(mbox_entry(*got))
                    seen.add(message_id)
                    fstate["count"] += 1
                    stats.new += 1
                    stats.per_folder[folder.display] += 1
                    state.data["dirty"] = True
                    since_save += 1
                if since_save >= STATE_SAVE_EVERY:
                    _checkpoint(out, state)
                    since_save = 0
                if time.monotonic() - last_log > progress_seconds:
                    logger.info("%s: %d new so far", folder.display, stats.new)
                    last_log = time.monotonic()
        finally:
            _checkpoint(out, state)
            since_save = 0
            out.close()
    return stats


def _checkpoint(out: t.BinaryIO, state: State) -> None:
    out.flush()
    os.fsync(out.fileno())
    state.save()


def connect(config: Config, secrets: Secrets) -> GmailApi:
    new_token = token_source(config, secrets)
    return GmailApi(new_token(), new_token)


def list_folders(api: t.Any, config: Config) -> list[Folder]:
    return plan_folders(api.list_labels(), config.include_spam_trash, config.exclude)


# --------------------------------------------------------------------------------------
# Archive and encryption
# --------------------------------------------------------------------------------------


def encrypt_command(config: Config, passphrase_fd: int | None) -> list[str]:
    """The command that reads a tarball on stdin and writes ciphertext to stdout."""
    if config.method == "age":
        args = ["age", "--encrypt"]
        for r in config.recipients:
            args += ["-r", r]
        if config.recipients_file:
            args += ["-R", str(config.recipients_file)]
        return args
    args = ["gpg", "--batch", "--yes", "--quiet", "--compress-algo", "none"]
    if config.passphrase:
        assert passphrase_fd is not None
        return args + [
            "--symmetric", "--cipher-algo", "AES256",
            "--pinentry-mode", "loopback", "--passphrase-fd", str(passphrase_fd),
        ]  # fmt: skip
    for r in config.recipients:
        args += ["--recipient", r]
    # Recipients are named in the config on purpose, so there's no one to prompt about trust.
    return args + ["--trust-model", "always", "--encrypt"]


def build_archive(config: Config, secrets: Secrets, mail_dir: Path, out_path: Path) -> None:
    """Stream mail_dir into an encrypted .tar.gz at out_path (written via a .part file)."""
    if shutil.which(config.method) is None:
        raise BackupError(f"`{config.method}` is not installed")
    files = sorted(mail_dir.glob("*.mbox"))
    if not files:
        raise BackupError(f"No mail to archive in {mail_dir}")
    stem = out_path.name.removesuffix("." + config.extension)
    manifest = {
        "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "format": "mboxrd, one file per Gmail folder",
        "files": {f.name: f.stat().st_size for f in files},
    }

    pass_r = pass_w = None
    passphrase_fd = None
    if config.passphrase:
        pass_r, pass_w = os.pipe()
        os.write(pass_w, secrets.resolve(config.passphrase).encode())
        os.close(pass_w)
        passphrase_fd = pass_r
    part = out_path.with_name(out_path.name + ".part")
    try:
        with open(part, "wb") as out, tempfile.TemporaryFile("w+") as err:
            proc = subprocess.Popen(
                encrypt_command(config, passphrase_fd),
                stdin=subprocess.PIPE, stdout=out, stderr=err,
                pass_fds=() if passphrase_fd is None else (passphrase_fd,),
            )  # fmt: skip
            assert proc.stdin is not None
            try:
                with tarfile.open(
                    fileobj=proc.stdin, mode="w|gz", compresslevel=config.compress_level
                ) as tar:
                    data = (json.dumps(manifest, indent=2) + "\n").encode()
                    info = tarfile.TarInfo(f"{stem}/manifest.json")
                    info.size, info.mtime = len(data), int(time.time())
                    tar.addfile(info, io.BytesIO(data))
                    for f in files:
                        tar.add(f, arcname=f"{stem}/{f.name}")
                proc.stdin.close()
            except BrokenPipeError:
                pass  # the encryptor died; its exit code and stderr say why
            code = proc.wait()
            err.seek(0)
            if code != 0:
                raise BackupError(f"`{config.method}` failed ({code}): {err.read().strip()}")
        if part.stat().st_size == 0:
            raise BackupError("Encryption produced an empty file")
        part.replace(out_path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    finally:
        if pass_r is not None:
            os.close(pass_r)


def restore_archive(archive: Path, dest: Path, identity: Path | None) -> list[str]:
    """Decrypt and unpack an archive. Returns the names of the extracted files."""
    if archive.name.endswith(".age"):
        args = ["age", "--decrypt"] + (["-i", str(identity)] if identity else [])
        args.append(str(archive))
    elif archive.name.endswith(".gpg"):
        args = ["gpg", "--decrypt", "--quiet", str(archive)]
    else:
        raise BackupError("Archive name must end in .age or .gpg")
    if shutil.which(args[0]) is None:
        raise BackupError(f"`{args[0]}` is not installed")
    dest.mkdir(parents=True, exist_ok=True)
    names = []
    with tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err)
        assert proc.stdout is not None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|gz") as tar:
                for member in tar:
                    if not member.isfile():
                        continue
                    # Drop the dated top folder so files land directly in dest.
                    member.name = member.name.split("/", 1)[-1]
                    tar.extract(member, dest, filter="data")
                    names.append(member.name)
        except tarfile.TarError as e:
            proc.kill()
            proc.wait()
            err.seek(0)
            raise BackupError(f"Couldn't unpack the archive ({e}). {err.read().strip()}") from e
        finally:
            proc.stdout.close()
        code = proc.wait()
        err.seek(0)
        if code != 0:
            raise BackupError(f"`{args[0]}` failed ({code}): {err.read().strip()}")
    return names


# --------------------------------------------------------------------------------------
# Upload and retention
# --------------------------------------------------------------------------------------


def rclone_join(remote: str, name: str) -> str:
    return remote + name if remote.endswith(("/", ":")) else f"{remote}/{name}"


def archive_regex(config: Config) -> re.Pattern:
    return re.compile(rf"{re.escape(config.prefix)}-\d{{8}}-\d{{6}}\.{re.escape(config.extension)}")


def old_archives(names: t.Iterable[str], config: Config, keep: int) -> list[str]:
    """Archive names to delete: all but the newest `keep` (the names sort by date)."""
    pattern = archive_regex(config)
    ours = sorted(n for n in names if pattern.fullmatch(n))
    return ours[:-keep] if keep > 0 and len(ours) > keep else []


def upload(dest: Destination, archive: Path, config: Config) -> None:
    if dest.type == "local":
        path = Path(dest.location).expanduser()
        if not path.is_dir():
            raise BackupError(f"{path} doesn't exist. Is the share mounted?")
        if dest.require_mount and not path.is_mount() and not any(
            p.is_mount() for p in path.parents if p != Path("/")
        ):
            raise BackupError(f"{path} isn't on a mounted filesystem")
        part = path / f".{archive.name}.part"
        try:
            shutil.copyfile(archive, part)
            if part.stat().st_size != archive.stat().st_size:
                raise BackupError(f"Copy to {path} is the wrong size")
            part.replace(path / archive.name)
        except OSError as e:
            raise BackupError(f"Copy to {path} failed: {e}") from e
        finally:
            part.unlink(missing_ok=True)
        names = [p.name for p in path.iterdir()]
        for name in old_archives(names, config, config.keep_last):
            logger.info("%s: pruning %s", dest.name, name)
            (path / name).unlink()
    elif dest.type == "rclone":
        target = rclone_join(dest.location, archive.name)
        run_cmd(["rclone", "copyto", str(archive), target, *dest.extra_args], check=True)
        proc = run_cmd(["rclone", "lsf", "--files-only", dest.location, *dest.extra_args], check=True)
        for name in old_archives(proc.stdout.splitlines(), config, config.keep_last):
            logger.info("%s: pruning %s", dest.name, name)
            run_cmd(["rclone", "deletefile", rclone_join(dest.location, name)], check=True)
    else:
        target = dest.location if dest.location.endswith("/") else dest.location + "/"
        run_cmd(
            ["rsync", "-t", "--partial", "--chmod=F600", *dest.extra_args, str(archive), target],
            check=True,
        )
        if config.keep_last:
            logger.info("%s: rsync can't prune old archives; remove them by hand", dest.name)


def check_tools(config: Config) -> None:
    needed = {config.method} | {d.type for d in config.destinations if d.type != "local"}
    missing = sorted(tool for tool in needed if shutil.which(tool) is None)
    if missing:
        raise BackupError(f"Not installed: {', '.join(missing)}")


# --------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------


def cmd_auth(config: Config, secrets: Secrets, port: int) -> int:
    client_id, client_secret = read_client(config.credentials, secrets)
    verifier, state = pysecrets.token_urlsafe(64), pysecrets.token_urlsafe(32)
    try:
        server = RedirectServer(port, state)
    except OSError as e:
        raise BackupError(f"Can't listen on port {port}: {e}") from e
    with server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}"
        url = make_auth_url(client_id, redirect_uri, verifier, state)
        print(f"Sign in with the account to back up:\n\n{url}\n", flush=True)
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
    if config.refresh_token.startswith("pass:"):
        entry = config.refresh_token.removeprefix("pass:")
        run_cmd(["pass", "insert", "--multiline", "--force", entry], check=True, stdin=token + "\n")
        logger.info("Signed in. Saved the refresh token to pass entry '%s'", entry)
    else:
        print(f"Signed in. Set this in the config:\n\nrefresh_token = {json.dumps(token)}")
    return 0


def cmd_folders(config: Config, secrets: Secrets) -> int:
    folders = list_folders(connect(config, secrets), config)
    print("Backed up in this order; each message is kept in the first folder that has it:")
    for i, f in enumerate(folders, 1):
        print(f"  {i:2}. {f.display:40} -> {f.filename}")
    return 0


def cmd_run(config: Config, state: State, secrets: Secrets, state_dir: Path, args) -> int:
    check_tools(config)
    api = connect(config, secrets)
    folders = list_folders(api, config)
    stats = sync_mailbox(api, folders, state, state_dir / "mail", dry_run=args.dry_run)
    for name, n in stats.per_folder.items():
        if n:
            logger.info("  %-40s %d new", name, n)
    logger.info("%d new message(s), %d already stored in another folder", stats.new, stats.duplicates)
    if args.dry_run:
        return 0

    if not (state.data["dirty"] or args.force):
        if config.skip_if_unchanged:
            logger.info("No new mail since the last upload; nothing to do")
            return 0
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = state_dir / "archives" / f"{config.prefix}-{stamp}.{config.extension}"
    archive.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Building %s", archive.name)
    build_archive(config, secrets, state_dir / "mail", archive)
    logger.info("Archive is %.1f MB", archive.stat().st_size / 1e6)

    failures = []
    for dest in config.destinations:
        try:
            logger.info("Uploading to %s (%s)", dest.name, dest.type)
            upload(dest, archive, config)
        except BackupError as e:
            logger.error("%s: %s", dest.name, e)
            failures.append(dest.name)
    if failures:
        logger.error("Upload failed for: %s. Rerun to retry.", ", ".join(failures))
        archive.unlink(missing_ok=True)  # rebuilt next run, since dirty stays set
        return 1
    state.data["dirty"] = False
    state.data["last_archive"] = archive.name
    state.save()
    if not config.keep_local:
        archive.unlink(missing_ok=True)
    logger.info("Done")
    return 0


def cmd_restore(archive: Path, dest: Path, identity: Path | None) -> int:
    names = restore_archive(archive, dest, identity)
    logger.info("Restored %d file(s) to %s", len(names), dest)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Encrypted Gmail backups to rclone/rsync/local.")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG_PATH, help="config file")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="state directory")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every command")
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("auth", help="sign in to Google and store the refresh token")
    auth.add_argument("--port", type=int, default=0, help="local port for the sign-in (default: any)")
    run = sub.add_parser("run", help="download new mail, archive, encrypt, upload")
    run.add_argument("--dry-run", action="store_true", help="count new mail and write nothing")
    run.add_argument("--force", action="store_true", help="archive and upload even if nothing is new")
    sub.add_parser("folders", help="show the folders that would be backed up")
    restore = sub.add_parser("restore", help="decrypt and unpack an archive")
    restore.add_argument("archive", type=Path)
    restore.add_argument("dest", type=Path, help="folder to unpack into")
    restore.add_argument("--identity", type=Path, help="age private key file")
    sub.add_parser("example-config", help="print an example config")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level="DEBUG" if args.verbose else "INFO",
        format="%(asctime)s [ %(levelname)-8s ] %(message)s",
        datefmt="%Y-%m-%d %I:%M:%S %p",
    )
    if args.command == "example-config":
        print(EXAMPLE_CONFIG, end="")
        return 0

    try:
        if args.command == "restore":
            return cmd_restore(args.archive, args.dest, args.identity)
        config = load_config(args.config)
        secrets = Secrets(config.pass_timeout)
        if args.command == "auth":
            return cmd_auth(config, secrets, args.port)
        if args.command == "folders":
            return cmd_folders(config, secrets)

        os.umask(0o077)  # mail and archives are private
        args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(args.state_dir / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.error("Another backup_gmail.py run is in progress")
                return 1
            state = State(args.state_dir / "state.json")
            return cmd_run(config, state, secrets, args.state_dir, args)
    except BackupError as e:
        logger.error("%s", e)
        return 1
    except KeyboardInterrupt:
        logger.warning("Interrupted. Downloaded mail is saved; rerun to resume.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
