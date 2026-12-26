#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Encrypted, incremental backups of all your Google Calendars to restic repositories.

Test: tests/python/test_backup_gcal.py
Run:  uv run tests/python/test_backup_gcal.py   (from the repo root)

    auth            Sign in to Google once and store the refresh token
    run             Download every calendar, then update the backup in every destination
    calendars       Show which calendars would be backed up
    restore         Restore the .ics and .json files from one destination
    restic          Run any restic command against one destination, credentials loaded
    example-config  Print a commented example config

How it works
------------
1. Every calendar in your calendar list is downloaded with the Google Calendar API, using
   read-only access: your own, ones shared with you, subscriptions (such as holidays), and
   ones hidden from the list. Use `exclude` to leave some out.
2. Each calendar becomes two files:
     <name>.json   everything the API returned, unmodified. This is the complete record.
     <name>.ics    the same events in iCalendar format, for importing into a calendar app.
                   A few Google-only details (such as event colors) are only in the .json.
3. Every destination holds one [restic](https://restic.net) repository, encrypted and
   deduplicated: data a repository already has isn't stored or uploaded again. A
   destination is a local folder (such as a mounted share), an rclone remote (Google
   Drive, Dropbox, S3, and so on) or an SFTP path. A missing repository is created on
   the first run.
4. A snapshot is added only when an event or calendar changed (or with `run --force`).
   Timestamps Google rewrites on its own, list order, and how a calendar is displayed
   (color, shown or hidden) don't count as changes. An event you delete from Google is
   missing from later snapshots but still in earlier ones, so `keep_last` is your undo
   window: the default keeps 30.
5. The files go into restic as one tar stream, so calendar data is never written to disk
   unencrypted.

If Google refuses access to one calendar, the rest are still backed up, the manifest lists
the one that's missing, and the run exits 1. Add it to `exclude` if that's permanent.

Not included: Google Tasks, sharing settings, and the contents of files attached to events
(only their links). For calendars shared with you as free/busy only, Google gives no details.

Requirements: Python 3.11+, restic 0.17+, and rclone or ssh if you use them.
`pass` is needed only if the config uses "pass:<entry>" strings. Those are replaced at
runtime with the first line of `pass show <entry>` (the whole entry for `credentials`),
so the config holds no secrets.

Config:  ~/.config/backup-gcal/config.toml  (`example-config` prints one)
State:   ~/.local/state/backup-gcal/        (only a lock file)


SETUP
-----
1. Google has no app passwords for calendars, so you need your own OAuth client.
   gcloud can't create it, so this once, open
   https://console.cloud.google.com/auth/overview/personal, create a "Desktop app"
   client in a new project, download its JSON file, and keep it in pass (or point
   `credentials` at the file itself):
       pass insert -m gcp/backup-scripts.json < client_secret_<id>.json
   Then enable the API with gcloud:
       project=$(pass show gcp/backup-scripts.json | jq -r .installed.project_id)
       gcloud services enable calendar-json.googleapis.com --project="$project"
   One project and client serve both backup_gmail.py and backup_gcal.py.
   Full guide: docs/google-backups.md in 1npo/scripts.
2. Install restic 0.17+ (Debian 13: `apt install restic`) and create the password that
   encrypts the repositories:
       pass generate --no-symbols backup-gcal/restic-password 40
   Keep a copy of it somewhere off this machine: without it the backups can never be
   decrypted.
3. Write the config, then:
       backup_gcal.py auth               # opens a browser; run once
       backup_gcal.py calendars
       backup_gcal.py run --dry-run      # counts events, writes nothing
       backup_gcal.py run
   If Google warns that it hasn't verified the app, it's your own app, so choose
   Advanced > "Go to ...". `auth` saves the token to the `refresh_token` entry in pass,
   replacing any old one. On a machine without a browser, run `auth --port 8765`, connect
   with `ssh -L 8765:127.0.0.1:8765 <machine>`, and open the printed URL locally.
4. Schedule `backup_gcal.py run` daily with a systemd user timer.


RESTORE AND IMPORT
------------------
Restore from any destination, by its name in the config:

    backup_gcal.py restore nas ./gcal

For an earlier state, list the snapshots and name one:

    backup_gcal.py restic nas snapshots
    backup_gcal.py restore nas ./gcal --snapshot <id>

That gives an .ics and a .json file per calendar, plus manifest.json. Import the .ics files:

  - Google Calendar (on the web): Settings > Import & export > Import. Create a new, empty
    calendar first and import into that, so you can check it before touching the original.
  - Thunderbird: Events and Tasks > Import, or open the file.
  - Apple Calendar: File > Import.
  - Outlook: File > Open & Export > Import/Export > "Import an iCalendar (.ics) file".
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
import time
import tomllib
import typing as t
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zoneinfo
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
DEFAULT_CONFIG_PATH = XDG_CONFIG_HOME / "backup-gcal" / "config.toml"
DEFAULT_STATE_DIR = XDG_STATE_HOME / "backup-gcal"

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
HTTP_TIMEOUT_SECONDS = 60
HTTP_ATTEMPTS = 6
AUTH_TIMEOUT_SECONDS = 600
SNAPSHOT_TAG = "backup-gcal"  # also the snapshots' host name
TAR_NAME = "gcal.tar"  # the one file in each snapshot
RESTIC_EXIT_NO_REPO = 10  # restic 0.17+: "repository does not exist"
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
# Ignored when deciding whether anything changed (the archive still has them). A real edit
# also changes some other field. "signature" belongs to an event's video call.
VOLATILE_KEYS = {"etag", "updated", "signature"}
# How a calendar is shown in your list, not what's in it.
DISPLAY_KEYS = {"colorId", "backgroundColor", "foregroundColor", "selected", "hidden"}

EXAMPLE_CONFIG = """\
# backup-gcal config. Strings written as "pass:<entry>" are read from `pass` at runtime.

[gcal]
# The JSON file downloaded for an OAuth client of type "Desktop app":
# a "pass:<entry>" holding the whole file, or the file's path.
credentials = "pass:gcp/backup-scripts.json"
refresh_token = "pass:backup-gcal/refresh-token"   # `backup_gcal.py auth` writes this entry
# Calendars to skip, by name or id as shown by `backup_gcal.py calendars`.
exclude = []
pass_timeout_seconds = 30

[restic]
password = "pass:backup-gcal/restic-password"
keep_last = 30                  # snapshots kept per destination (0 = never remove any)

# One block per destination, updated in this order.
[[destinations]]
name = "nas"
type = "local"
path = "/mnt/net/nas/backups/gcal"   # must already exist (so an unmounted share is caught)
# require_mount = true                # also require that it is a mount point

[[destinations]]
name = "gdrive"
type = "rclone"
remote = "gdrive:Backups/gcal"       # any `rclone listremotes` entry plus a path

# [[destinations]]
# name = "box"
# type = "sftp"
# target = "user@host:/backups/gcal"   # ssh must log in without asking for a password
"""


class BackupError(Exception):
    """A failure that stops the current operation."""


# --------------------------------------------------------------------------------------
# Commands and secrets
# --------------------------------------------------------------------------------------


def run_cmd(
    args: list[str],
    timeout: float | None = None,
    check: bool = False,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. External calls go through here."""
    logger.debug("Running: %s", " ".join(args))
    try:
        proc = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, input=stdin, env=env, cwd=cwd
        )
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
    type: str  # local | rclone | sftp
    location: str  # path, rclone remote, or SFTP target
    require_mount: bool = False

    @property
    def repository(self) -> str:
        """The restic repository string."""
        if self.type == "local":
            return str(Path(self.location).expanduser().resolve())
        return f"{self.type}:{self.location}"


@dataclass
class Config:
    credentials: str  # pass: reference or path of the OAuth client's JSON file
    refresh_token: str  # may be a pass: reference
    exclude: set[str]
    pass_timeout: float
    password: str  # of the restic repositories; may be a pass: reference
    keep_last: int
    destinations: list[Destination] = field(default_factory=list)


def load_config(path: Path) -> Config:
    if not path.exists():
        raise BackupError(f"Config not found: {path}. Run `example-config` to create one.")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    try:
        gcal = raw["gcal"]
        restic = raw["restic"]
        destinations = []
        for d in raw["destinations"]:
            kind = d["type"]
            key = {"local": "path", "rclone": "remote", "sftp": "target"}.get(kind)
            if key is None:
                raise BackupError(f"Destination '{d['name']}': unknown type '{kind}'")
            destinations.append(
                Destination(
                    name=d["name"],
                    type=kind,
                    location=d[key],
                    require_mount=bool(d.get("require_mount", False)),
                )
            )
        config = Config(
            credentials=gcal["credentials"],
            refresh_token=gcal["refresh_token"],
            exclude=set(gcal.get("exclude", [])),
            pass_timeout=float(gcal.get("pass_timeout_seconds", 30)),
            password=restic["password"],
            keep_last=int(restic.get("keep_last", 30)),
            destinations=destinations,
        )
    except KeyError as e:
        raise BackupError(f"Config {path} is missing required key {e}") from None
    if not config.destinations:
        raise BackupError(f"Config {path} has no [[destinations]]")
    names = [d.name for d in config.destinations]
    if len(set(names)) != len(names):
        raise BackupError(f"Config {path} has duplicate destination names")
    return config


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
                ". The sign-in expired or was revoked: run `backup_gcal.py auth` again. If this "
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


def get_access_token(config: Config, secrets: Secrets) -> str:
    client_id, client_secret = read_client(config.credentials, secrets)
    return post_token(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": secrets.resolve(config.refresh_token),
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
# Download
# --------------------------------------------------------------------------------------


class AccessError(BackupError):
    """Google refused one resource (403 or 404). Other calendars may still work."""


class CalendarApi:
    def __init__(self, access_token: str):
        self._token = access_token

    def get(self, path: str, **params: str) -> dict[str, t.Any]:
        """GET one page, retrying rate limits, server errors and network failures."""
        url = f"{API_URL}/{path}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}"})
        for attempt in range(1, HTTP_ATTEMPTS + 1):
            logger.debug("GET %s", url)
            try:
                with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                message, reasons = self._error_details(e)
                retry = e.code == 429 or e.code >= 500 or bool(reasons & RATE_LIMIT_REASONS)
                if not retry:
                    kind = AccessError if e.code in (403, 404) else BackupError
                    raise kind(f"Google Calendar API error {e.code}: {message}") from None
                problem = f"HTTP {e.code}: {message}"
            except (OSError, http.client.HTTPException, ValueError) as e:
                problem = str(e)
            if attempt < HTTP_ATTEMPTS:
                logger.warning("%s; retrying", problem)
                time.sleep(2 ** (attempt - 1))
        raise BackupError(f"Google Calendar API failed {HTTP_ATTEMPTS} times: {problem}")

    @staticmethod
    def _error_details(e: urllib.error.HTTPError) -> tuple[str, set[str]]:
        try:
            error = json.loads(e.read())["error"]
            return error.get("message", e.reason), {
                d.get("reason", "") for d in error.get("errors", [])
            }
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
            return str(e.reason), set()

    def get_all(self, path: str, **params: str) -> tuple[list[dict], dict[str, t.Any]]:
        """Every item from every page, plus the last page's other fields."""
        items: list[dict] = []
        while True:
            page = self.get(path, **params)
            items += page.pop("items", [])
            token = page.get("nextPageToken")
            if not token:
                return items, page
            params["pageToken"] = token


def display_name(entry: dict) -> str:
    return entry.get("summaryOverride") or entry.get("summary") or entry["id"]


def list_calendars(api: t.Any, exclude: set[str]) -> list[dict]:
    """Calendar list entries to back up: the primary calendar first, then by name."""
    entries, _ = api.get_all("users/me/calendarList", showHidden="true", maxResults="250")
    known = {n for e in entries for n in (e["id"], e.get("summary"), display_name(e))}
    for name in sorted(exclude - known):
        logger.warning("Excluded calendar '%s' doesn't exist", name)
    kept = [e for e in entries if not {e["id"], e.get("summary"), display_name(e)} & exclude]
    if not kept:
        raise BackupError("No calendars to back up")
    return sorted(kept, key=lambda e: (not e.get("primary"), display_name(e).lower(), e["id"]))


def file_stems(entries: list[dict]) -> dict[str, str]:
    """A unique, safe file name (without extension) for each calendar id."""
    stems: dict[str, str] = {}
    used = {"manifest"}
    for entry in entries:
        base = re.sub(r"[\x00-\x1f/\\:*?\"<>|]", "_", display_name(entry))
        # 180 bytes leaves room for a suffix within the usual 255-byte limit.
        base = base.encode()[:180].decode(errors="ignore").strip(". ") or "_"
        stem, n = base, 1
        while stem.lower() in used:  # some filesystems ignore case
            n += 1
            stem = f"{base} ({n})"
        used.add(stem.lower())
        stems[entry["id"]] = stem
    return stems


@dataclass
class Snapshot:
    calendars: list[dict] = field(default_factory=list)  # {"calendar", "info", "events"}
    failed: dict[str, str] = field(default_factory=dict)  # {calendar id: error}

    @property
    def event_count(self) -> int:
        return sum(len(c["events"]) for c in self.calendars)

    def digest(self) -> str:
        """Hash of what's in the calendars, to tell whether a new snapshot is worth making."""
        calendars = [
            {
                "calendar": {k: v for k, v in c["calendar"].items() if k not in DISPLAY_KEYS},
                "events": c["events"],
            }
            for c in self.calendars
        ]
        data = json.dumps([comparable(calendars), sorted(self.failed)], sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()


def comparable(value: t.Any) -> t.Any:
    """API data without what Google can change on its own: VOLATILE_KEYS and list order."""
    if isinstance(value, dict):
        return {k: comparable(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return sorted((comparable(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    return value


def download(api: t.Any, entries: list[dict]) -> Snapshot:
    snapshot = Snapshot()
    for entry in entries:
        path = f"calendars/{urllib.parse.quote(entry['id'], safe='')}/events"
        try:
            events, info = api.get_all(path, maxResults="2500")
        except AccessError as e:
            logger.error("%s: %s", display_name(entry), e)
            snapshot.failed[entry["id"]] = str(e)
            continue
        for key in ("nextSyncToken", "etag"):
            info.pop(key, None)
        events.sort(key=lambda event: event["id"])
        logger.info("  %-40s %d event(s)", display_name(entry), len(events))
        snapshot.calendars.append({"calendar": entry, "info": info, "events": events})
    if not snapshot.calendars:
        raise BackupError("None of the calendars could be downloaded")
    return snapshot


# --------------------------------------------------------------------------------------
# iCalendar
# --------------------------------------------------------------------------------------

UTC_NAMES = {"UTC", "Etc/UTC", "GMT", "Etc/GMT"}
TZID_RE = re.compile(r"^[A-Z-]+;(?:[^:]*;)?TZID=([^;:]+)")
TZ_YEARS_AHEAD = 10  # how far past today the time zone definitions go


def ics_text(value: str) -> str:
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    value = re.sub(r"\r\n|\r|\n", "\\\\n", value)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", value)


def ics_param(value: str) -> str:
    """A quoted parameter value, which can't contain quotes or control characters."""
    return '"' + re.sub(r"[\x00-\x1f\x7f]", " ", value).replace('"', "'") + '"'


def fold(line: str) -> str:
    """Split a line into 75-byte pieces, never inside a character."""
    pieces, current, size = [], "", 0
    for char in line:
        n = len(char.encode())
        if size + n > 75:
            pieces.append(current)
            current, size = " ", 1
        current += char
        size += n
    return "\r\n".join([*pieces, current])


def load_zone(name: str | None) -> zoneinfo.ZoneInfo | None:
    """The named time zone, or None if it's UTC or unknown (times are then written in UTC)."""
    if not name or name in UTC_NAMES:
        return None
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        return None


def ics_utc(stamp: str) -> str:
    return dt.datetime.fromisoformat(stamp).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ics_time(prop: str, when: dict, zone_name: str | None = None) -> str:
    """A date or date-time property from an API {"date"} or {"dateTime", "timeZone"} object."""
    if "date" in when:
        return f"{prop};VALUE=DATE:{when['date'].replace('-', '')}"
    name = zone_name or when.get("timeZone")
    zone = load_zone(name)
    if zone is None:
        return f"{prop}:{ics_utc(when['dateTime'])}"
    local = dt.datetime.fromisoformat(when["dateTime"]).astimezone(zone)
    return f"{prop};TZID={name}:{local.strftime('%Y%m%dT%H%M%S')}"


def ics_person(prop: str, person: dict, params: str = "") -> str | None:
    if not person.get("email"):
        return None
    name = f";CN={ics_param(person['displayName'])}" if person.get("displayName") else ""
    return f"{prop}{name}{params}:mailto:{person['email']}"


PARTSTAT = {
    "needsAction": "NEEDS-ACTION",
    "declined": "DECLINED",
    "tentative": "TENTATIVE",
    "accepted": "ACCEPTED",
}


def ics_event(event: dict, master: dict | None, exdates: list[dict], reminders: list[dict]) -> list[str]:
    """VEVENT lines. `master` is the recurring event that `event` is a changed instance of."""
    stamp = event.get("updated") or event.get("created") or "1970-01-01T00:00:00Z"
    lines = ["BEGIN:VEVENT", f"UID:{ics_text(event['iCalUID'])}", f"DTSTAMP:{ics_utc(stamp)}"]
    lines.append(ics_time("DTSTART", event["start"]))
    if "end" in event and not event.get("endTimeUnspecified"):
        lines.append(ics_time("DTEND", event["end"]))
    if event.get("originalStartTime"):
        # Must be written in the same time zone as the recurring event's DTSTART.
        zone_name = master["start"].get("timeZone") if master else None
        lines.append(ics_time("RECURRENCE-ID", event["originalStartTime"], zone_name))
    lines += event.get("recurrence", [])  # already iCalendar lines
    lines += [ics_time("EXDATE", when, event["start"].get("timeZone")) for when in exdates]
    for prop, key in (("SUMMARY", "summary"), ("DESCRIPTION", "description"), ("LOCATION", "location")):
        if event.get(key):
            lines.append(f"{prop}:{ics_text(event[key])}")
    if event.get("status"):
        lines.append(f"STATUS:{event['status'].upper()}")
    lines.append("TRANSP:" + event.get("transparency", "opaque").upper())
    if event.get("visibility") in ("public", "private", "confidential"):
        lines.append(f"CLASS:{event['visibility'].upper()}")
    lines.append(f"SEQUENCE:{event.get('sequence', 0)}")
    for prop, key in (("CREATED", "created"), ("LAST-MODIFIED", "updated")):
        if event.get(key):
            lines.append(f"{prop}:{ics_utc(event[key])}")
    attendees = event.get("attendees", [])
    if attendees:
        lines.append(ics_person("ORGANIZER", event.get("organizer", {})) or "")
    for person in attendees:
        role = "OPT-PARTICIPANT" if person.get("optional") else "REQ-PARTICIPANT"
        status = PARTSTAT.get(person.get("responseStatus", ""), "NEEDS-ACTION")
        lines.append(ics_person("ATTENDEE", person, f";ROLE={role};PARTSTAT={status}") or "")
    if event.get("hangoutLink"):
        lines.append(f"X-GOOGLE-CONFERENCE:{event['hangoutLink']}")
    for a in event.get("attachments", []):
        if a.get("fileUrl"):
            lines.append(f"ATTACH:{a['fileUrl']}")
    own = event.get("reminders", {})
    for r in reminders if own.get("useDefault") else own.get("overrides", []):
        lines += [
            "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder",
            f"TRIGGER:-PT{r['minutes']}M", "END:VALARM",
        ]  # fmt: skip
    lines.append("END:VEVENT")
    return [line for line in lines if line]


def ics_offset(delta: dt.timedelta) -> str:
    seconds = int(delta.total_seconds())
    sign, seconds = ("-", -seconds) if seconds < 0 else ("+", seconds)
    text = f"{sign}{seconds // 3600:02}{seconds // 60 % 60:02}"
    return text + (f"{seconds % 60:02}" if seconds % 60 else "")


def ics_timezone(name: str, first_year: int, last_year: int) -> list[str]:
    """VTIMEZONE lines that list every UTC offset change in the given years."""
    zone = zoneinfo.ZoneInfo(name)

    def observance(at: dt.datetime, before: dt.timedelta) -> list[str]:
        local = at.astimezone(zone)
        kind = "DAYLIGHT" if local.dst() else "STANDARD"
        onset = (at + before).strftime("%Y%m%dT%H%M%S")  # wall clock just before the change
        return [
            f"BEGIN:{kind}", f"DTSTART:{onset}", f"TZOFFSETFROM:{ics_offset(before)}",
            f"TZOFFSETTO:{ics_offset(local.utcoffset())}", f"TZNAME:{local.tzname()}", f"END:{kind}",
        ]  # fmt: skip

    def offset(at: dt.datetime) -> dt.timedelta:
        return at.astimezone(zone).utcoffset()

    now = dt.datetime(first_year, 1, 1, tzinfo=dt.timezone.utc)
    end = dt.datetime(last_year + 1, 1, 1, tzinfo=dt.timezone.utc)
    lines = ["BEGIN:VTIMEZONE", f"TZID:{name}", *observance(now, offset(now))]
    while now < end:
        later = now + dt.timedelta(days=7)
        if offset(later) != offset(now):
            low, high = now, later
            while high - low > dt.timedelta(seconds=1):
                middle = low + dt.timedelta(seconds=(high - low) // dt.timedelta(seconds=2))
                low, high = (middle, high) if offset(middle) == offset(now) else (low, middle)
            lines += observance(high, offset(now))
        now = later
    return [*lines, "END:VTIMEZONE"]


def to_ics(entry: dict, info: dict, events: list[dict]) -> str:
    """One calendar as an iCalendar file."""
    by_id = {e["id"]: e for e in events}
    exdates: dict[str, list[dict]] = {}
    for e in events:
        if e.get("status") == "cancelled" and e.get("recurringEventId") and e.get("originalStartTime"):
            exdates.setdefault(e["recurringEventId"], []).append(e["originalStartTime"])
    reminders = info.get("defaultReminders") or entry.get("defaultReminders", [])

    body: list[str] = []
    years = [dt.date.today().year]
    for e in events:
        if e.get("status") == "cancelled" or "start" not in e:
            continue
        master = by_id.get(e.get("recurringEventId", ""))
        if master is not None and "start" not in master:
            master = None
        body += ics_event(e, master, exdates.get(e["id"], []), reminders)
        years.append(int((e["start"].get("date") or e["start"]["dateTime"])[:4]))

    head = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//backup_gcal.py//EN", "CALSCALE:GREGORIAN"]
    head.append(f"X-WR-CALNAME:{ics_text(display_name(entry))}")
    if entry.get("timeZone"):
        head.append(f"X-WR-TIMEZONE:{entry['timeZone']}")
    if entry.get("description"):
        head.append(f"X-WR-CALDESC:{ics_text(entry['description'])}")
    for name in sorted({m.group(1) for line in body if (m := TZID_RE.match(line))}):
        if load_zone(name):
            first = max(1970, min(years) - 1)
            head += ics_timezone(name, first, dt.date.today().year + TZ_YEARS_AHEAD)
    return "\r\n".join(fold(line) for line in [*head, *body, "END:VCALENDAR"]) + "\r\n"


def make_files(snapshot: Snapshot) -> dict[str, bytes]:
    """The snapshot's contents: {file name: data}."""
    stems = file_stems([c["calendar"] for c in snapshot.calendars])
    files: dict[str, bytes] = {}
    listing = []
    for c in snapshot.calendars:
        entry, stem = c["calendar"], stems[c["calendar"]["id"]]
        files[f"{stem}.json"] = (json.dumps(c, indent=1, ensure_ascii=False) + "\n").encode()
        files[f"{stem}.ics"] = to_ics(entry, c["info"], c["events"]).encode()
        listing.append(
            {
                "id": entry["id"],
                "name": display_name(entry),
                "access": entry.get("accessRole"),
                "events": len(c["events"]),
                "files": [f"{stem}.ics", f"{stem}.json"],
            }
        )
    manifest = {
        "format": "per calendar: .json (Google Calendar API data) and .ics (iCalendar)",
        "calendars": listing,
        "failed": snapshot.failed,
    }
    return {"manifest.json": (json.dumps(manifest, indent=2) + "\n").encode(), **files}


# --------------------------------------------------------------------------------------
# restic
# --------------------------------------------------------------------------------------


class Restic:
    """restic commands against one destination's repository."""

    def __init__(self, dest: Destination, password: str):
        self.dest = dest
        self.env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND", "RESTIC_REPOSITORY_FILE")
        }
        self.env |= {"RESTIC_REPOSITORY": dest.repository, "RESTIC_PASSWORD": password}

    def args(self, *args: str) -> list[str]:
        cmd = ["restic"]
        if self.dest.type == "sftp":
            # Never let ssh fall back to an interactive password prompt.
            cmd += ["-o", "sftp.args=-oBatchMode=yes"]
        return cmd + list(args)

    def run(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        proc = run_cmd(self.args(*args), env=self.env, cwd=cwd)
        if proc.returncode != 0:
            raise BackupError(f"restic {args[0]} failed: {proc.stderr.strip()}")
        return proc

    def check_folder(self) -> None:
        """A local destination must exist, so an unmounted share is never written into."""
        if self.dest.type != "local":
            return
        path = Path(self.dest.repository)
        if not path.is_dir():
            raise BackupError(f"{path} doesn't exist. Is the share mounted?")
        if self.dest.require_mount and not path.is_mount() and not any(
            p.is_mount() for p in path.parents if p != Path("/")
        ):
            raise BackupError(f"{path} isn't on a mounted filesystem")

    def init_if_missing(self) -> None:
        proc = run_cmd(self.args("cat", "config"), env=self.env)
        if proc.returncode == RESTIC_EXIT_NO_REPO:
            logger.info("%s: creating the repository", self.dest.name)
            self.run("init")
        elif proc.returncode != 0:
            raise BackupError(f"Couldn't open the repository: {proc.stderr.strip()}")

    def holds(self, digest: str) -> bool:
        """Whether the latest snapshot already has these calendars."""
        proc = self.run("snapshots", "--json", "--tag", SNAPSHOT_TAG, "--latest", "1")
        snapshots = json.loads(proc.stdout or "[]")
        return bool(snapshots) and f"digest-{digest}" in snapshots[-1].get("tags", [])

    def binary(self, *args: str, data: bytes | None = None) -> bytes:
        """Like run, for a command that reads or writes a file's contents."""
        proc = subprocess.run(self.args(*args), env=self.env, input=data, capture_output=True)
        if proc.returncode != 0:
            error = proc.stderr.decode(errors="replace").strip()
            raise BackupError(f"restic {args[0]} failed: {error}")
        return proc.stdout

    def update(self, tar: bytes, digest: str, keep_last: int, force: bool = False) -> None:
        """Add a snapshot if the calendars changed, then drop the oldest ones."""
        self.check_folder()
        self.init_if_missing()
        self.run("unlock")  # removes only stale locks, such as a killed run's
        if not force and self.holds(digest):
            logger.info("%s: nothing changed", self.dest.name)
        else:
            self.binary(
                "backup", "--stdin", "--stdin-filename", TAR_NAME,
                "--tag", f"{SNAPSHOT_TAG},digest-{digest}", "--host", SNAPSHOT_TAG,
                data=tar,
            )  # fmt: skip
            logger.info("%s: snapshot saved", self.dest.name)
        if keep_last:
            self.run(
                "forget", "--tag", SNAPSHOT_TAG, "--group-by", "host",
                "--keep-last", str(keep_last), "--prune",
            )  # fmt: skip


def make_tar(files: dict[str, bytes]) -> bytes:
    """An uncompressed tar with fixed times, so that unchanged files give the same bytes
    and restic can deduplicate them. restic does the compressing."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def check_tools(config: Config) -> None:
    needed = {"restic"}
    needed |= {{"rclone": "rclone", "sftp": "ssh"}[d.type] for d in config.destinations if d.type != "local"}
    missing = sorted(tool for tool in needed if shutil.which(tool) is None)
    if missing:
        raise BackupError(f"Not installed: {', '.join(missing)}")


def find_destination(config: Config, name: str) -> Destination:
    for dest in config.destinations:
        if dest.name == name:
            return dest
    names = ", ".join(d.name for d in config.destinations)
    raise BackupError(f"No destination named '{name}'. The config has: {names}")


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


def cmd_calendars(config: Config, secrets: Secrets) -> int:
    entries = list_calendars(CalendarApi(get_access_token(config, secrets)), config.exclude)
    stems = file_stems(entries)
    for e in entries:
        print(f"{display_name(e)}\n    id: {e['id']}\n    access: {e.get('accessRole')}")
        print(f"    file: {stems[e['id']]}.ics")
    return 0


def cmd_run(config: Config, secrets: Secrets, args) -> int:
    check_tools(config)
    password = secrets.resolve(config.password)
    api = CalendarApi(get_access_token(config, secrets))
    snapshot = download(api, list_calendars(api, config.exclude))
    logger.info("%d event(s) in %d calendar(s)", snapshot.event_count, len(snapshot.calendars))
    if snapshot.failed:
        logger.error("%d calendar(s) could not be downloaded", len(snapshot.failed))
    result = 1 if snapshot.failed else 0
    if args.dry_run:
        return result

    digest = snapshot.digest()
    tar = make_tar(make_files(snapshot))
    failures = []
    for dest in config.destinations:
        try:
            logger.info("Updating %s (%s)", dest.name, dest.type)
            Restic(dest, password).update(tar, digest, config.keep_last, args.force)
        except BackupError as e:
            logger.error("%s: %s", dest.name, e)
            failures.append(dest.name)
    if failures:
        logger.error("Backup failed for: %s. Rerun to retry.", ", ".join(failures))
        return 1
    logger.info("Done")
    return result


def cmd_restore(config: Config, secrets: Secrets, name: str, target: Path, snapshot: str) -> int:
    restic = Restic(find_destination(config, name), secrets.resolve(config.password))
    restic.check_folder()
    data = restic.binary("dump", "--tag", SNAPSHOT_TAG, snapshot, TAR_NAME)
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        names = tar.getnames()
        tar.extractall(target, filter="data")
    logger.info("Restored %d file(s) to %s", len(names), target)
    return 0


def cmd_restic(config: Config, secrets: Secrets, name: str, restic_args: list[str]) -> int:
    restic = Restic(find_destination(config, name), secrets.resolve(config.password))
    restic.check_folder()
    return subprocess.run(restic.args(*restic_args), env=restic.env).returncode


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Encrypted, incremental Google Calendar backups with restic."
    )
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG_PATH, help="config file")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="state directory")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every command and request")
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("auth", help="sign in to Google and store the refresh token")
    auth.add_argument("--port", type=int, default=0, help="local port for the sign-in (default: any)")
    run = sub.add_parser("run", help="download calendars and update every destination")
    run.add_argument("--dry-run", action="store_true", help="count events and write nothing")
    run.add_argument("--force", action="store_true", help="add a snapshot even if nothing changed")
    sub.add_parser("calendars", help="show the calendars that would be backed up")
    restore = sub.add_parser("restore", help="restore the calendar files from one destination")
    restore.add_argument("name", help="destination name from the config")
    restore.add_argument("dest", type=Path, help="folder to restore into")
    restore.add_argument("--snapshot", default="latest", help="snapshot id (default: latest)")
    restic = sub.add_parser("restic", help="run a restic command against one destination")
    restic.add_argument("name", help="destination name from the config")
    restic.add_argument("restic_args", nargs=argparse.REMAINDER, help="for example: snapshots")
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

    os.umask(0o077)  # calendars are private
    try:
        config = load_config(args.config)
        secrets = Secrets(config.pass_timeout)
        if args.command == "auth":
            return cmd_auth(config, secrets, args.port)
        if args.command == "calendars":
            return cmd_calendars(config, secrets)
        if args.command == "restore":
            return cmd_restore(config, secrets, args.name, args.dest, args.snapshot)
        if args.command == "restic":
            return cmd_restic(config, secrets, args.name, args.restic_args)
        if args.dry_run:
            return cmd_run(config, secrets, args)

        args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(args.state_dir / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.error("Another backup_gcal.py run is in progress")
                return 1
            return cmd_run(config, secrets, args)
    except BackupError as e:
        logger.error("%s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
