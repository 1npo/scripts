#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Encrypted backups of a whole Gmail account, uploaded to rclone/rsync/local destinations.

Test: tests/python/test_backup_gmail.py
Run:  uv run tests/python/test_backup_gmail.py   (from the repo root)

    run             Download new mail, build an encrypted archive, upload it everywhere
    folders         Show which Gmail folders would be backed up, in what order
    restore         Decrypt and unpack an archive into a folder of .mbox files
    example-config  Print a commented example config

How it works
------------
1. Mail is downloaded over IMAP into one standard .mbox file per Gmail folder. Folders
   are read in this order: INBOX, Sent Mail, every other label/folder, then All Mail.
   Gmail labels overlap, so each message is stored once, in the first folder that
   holds it (matched by Gmail's own message id). Mail that is in neither INBOX nor Sent
   therefore lands in its label's folder, or in All Mail if it has no label (archived).
   Spam and Trash are skipped unless `include_spam_trash = true`. Starred and
   Important are views of other folders, so they're skipped too.
2. The mbox files are kept between runs, so each run downloads only new mail. Mail you
   delete from Gmail stays in the backup. (The staging folder is not encrypted: keep it
   on an encrypted disk.)
3. When there's new mail (or with `run --force`), the mbox files are streamed into a
   .tar.gz and encrypted with age or gpg. No unencrypted archive is ever written.
4. The archive is uploaded to every destination: a local folder (such as a mounted
   share), an rclone remote (Google Drive, Dropbox, S3, SFTP, and so on), or an
   rsync target. Old archives are pruned (`keep_last`) on local and rclone destinations.

Requirements: Python 3.11+, age or gpg, and rclone and/or rsync if you use them.
`pass` is needed only if the config uses "pass:<entry>" strings. Those are replaced at
runtime with the first line of `pass show <entry>`, so the config holds no secrets.

Config:  ~/.config/backup-gmail/config.toml  (`example-config` prints one)
State:   ~/.local/state/backup-gmail/        (mbox files, state.json, archives)


SETUP
-----
1. In Gmail: Settings > Forwarding and POP/IMAP > Enable IMAP. Leave "Limit IMAP folder
   size" off, and make sure All Mail is ticked under "Show in IMAP" (archived mail
   lives only there).
2. Turn on 2-Step Verification, then create an app password at
   https://myaccount.google.com/apppasswords. Store it:
       pass insert backup-gmail/app-password
   (Google Workspace accounts may have IMAP app passwords disabled by the admin.)
3. Create an encryption key and keep the private half OFF this machine:
       age-keygen -o gmail-backup.key     # prints the public key (age1...)
   Put the public key in `[encryption] recipients`. Anyone with the private key
   can read the archives, and without it they can never be read. For gpg, use the
   key id of a public key in your keyring instead, or set a `passphrase`.
4. Write the config, then:
       backup_gmail.py folders
       backup_gmail.py run --dry-run      # counts new mail, writes nothing
       backup_gmail.py run
   Google limits IMAP downloads (about 2.5 GB/day). A big mailbox can take several
   days to copy the first time. When Google cuts you off, the run stops, saves its
   progress and exits 1; rerun it (or let the timer) to resume. No archive is made
   until every folder is complete.
5. Schedule `backup_gmail.py run` daily with a systemd user timer. For gpg
   destinations that prompt for a passphrase, use a recipient key instead.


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
import imaplib
import io
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import typing as t
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
DEFAULT_CONFIG_PATH = XDG_CONFIG_HOME / "backup-gmail" / "config.toml"
DEFAULT_STATE_DIR = XDG_STATE_HOME / "backup-gmail"

IMAP_TIMEOUT_SECONDS = 120
FETCH_BATCH = 500  # UIDs per message-id lookup
STATE_SAVE_EVERY = 200  # messages between saves of state.json
PROGRESS_LOG_SECONDS = 60
SKIPPED_FLAGS = {"\\noselect", "\\nonexistent", "\\flagged", "\\important"}
SPAM_TRASH_FLAGS = {"\\trash", "\\junk"}

EXAMPLE_CONFIG = """\
# backup-gmail config. Strings written as "pass:<entry>" are read from `pass` at runtime.

[gmail]
user = "you@gmail.com"
password = "pass:backup-gmail/app-password"   # a Google app password, not your login
host = "imap.gmail.com"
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
    args: list[str], timeout: float | None = None, check: bool = False
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. Short external calls go through here."""
    logger.debug("Running: %s", " ".join(args))
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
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

    def _read(self, entry: str) -> str:
        try:
            proc = run_cmd(["pass", "show", entry], timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise BackupError(
                f"`pass show {entry}` timed out after {self.timeout:g}s. Is gpg-agent unlocked?"
            ) from None
        if proc.returncode != 0:
            raise BackupError(f"`pass show {entry}` failed: {proc.stderr.strip()}")
        lines = proc.stdout.splitlines()
        if not lines or not lines[0]:
            raise BackupError(f"pass entry '{entry}' is empty")
        return lines[0]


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
    user: str
    password: str  # may be a pass: reference
    host: str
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
            user=gmail["user"],
            password=gmail["password"],
            host=gmail.get("host", "imap.gmail.com"),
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

    folders: {imap name: {"uidvalidity", "last_uid", "count"}}
    seen:    Gmail message ids already stored in some mbox file
    dirty:   mail has arrived since the last archive was uploaded everywhere
    """

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, t.Any] = {"folders": {}, "seen": [], "dirty": False}
        if path.exists():
            self.data.update(json.loads(path.read_text()))
        self.seen: set[str] = set(self.data["seen"])

    def folder(self, name: str) -> dict[str, int]:
        return self.data["folders"].setdefault(name, {"uidvalidity": 0, "last_uid": 0, "count": 0})

    def save(self) -> None:
        self.data["seen"] = sorted(self.seen)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, sort_keys=True) + "\n")
        tmp.replace(self.path)


# --------------------------------------------------------------------------------------
# Gmail folders
# --------------------------------------------------------------------------------------


def decode_utf7(name: str) -> str:
    """Decode an IMAP modified UTF-7 folder name ("&AOk-" -> "é")."""

    def repl(m: re.Match) -> str:
        if m.group(1) == "":
            return "&"
        b64 = m.group(1).replace(",", "/")
        b64 += "=" * (-len(b64) % 4)
        return base64.b64decode(b64).decode("utf-16-be")

    return re.sub(r"&([^-]*)-", repl, name)


@dataclass(frozen=True)
class Folder:
    name: str  # as the server knows it, for SELECT
    flags: frozenset[str]
    rank: int

    @property
    def display(self) -> str:
        return decode_utf7(self.name)

    @property
    def filename(self) -> str:
        label = self.display.removeprefix("[Gmail]/").replace("/", " - ")
        label = re.sub(r"[\x00-\x1f\\:*?\"<>|]", "_", label).strip(". ") or "_"
        return f"{label}.mbox"


LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>[^"]*)"|NIL)\s+(?P<name>.+)$')


def parse_list_line(line: bytes) -> tuple[frozenset[str], str] | None:
    m = LIST_RE.match(line.strip())
    if not m:
        return None
    name = m.group("name").decode("ascii", "replace")
    if name.startswith('"') and name.endswith('"'):
        name = re.sub(r"\\(.)", r"\1", name[1:-1])
    flags = frozenset(f.lower() for f in m.group("flags").decode().split())
    return flags, name


def plan_folders(
    entries: t.Iterable[bytes | tuple], include_spam_trash: bool, exclude: set[str]
) -> list[Folder]:
    """Folders to back up, in the order that decides which folder keeps each message."""
    folders = []
    for entry in entries:
        if isinstance(entry, tuple):
            entry = entry[0]
        parsed = parse_list_line(entry) if isinstance(entry, bytes) else None
        if parsed is None:
            continue
        flags, name = parsed
        if flags & SKIPPED_FLAGS:
            continue
        if flags & SPAM_TRASH_FLAGS and not include_spam_trash:
            continue
        if name in exclude or decode_utf7(name) in exclude:
            continue
        if name.upper() == "INBOX":
            rank = 0
        elif "\\sent" in flags:
            rank = 1
        elif "\\all" in flags:
            rank = 3
        else:
            rank = 2
        folders.append(Folder(name, flags, rank))
    return sorted(folders, key=lambda f: (f.rank, f.display.lower()))


def quote_mailbox(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


# --------------------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------------------

FROM_LINE_RE = re.compile(rb"^(>*From )", re.MULTILINE)
UID_RE = re.compile(rb"\bUID (\d+)")
MSGID_RE = re.compile(rb"X-GM-MSGID (\d+)")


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


def _fetch_ids(imap: t.Any, uids: list[int]) -> dict[int, str]:
    """Map each UID to its Gmail message id."""
    typ, data = imap.uid("FETCH", ",".join(map(str, uids)), "(X-GM-MSGID)")
    if typ != "OK":
        raise BackupError(f"IMAP FETCH of message ids failed: {data}")
    ids: dict[int, str] = {}
    for item in data:
        head = item[0] if isinstance(item, tuple) else item
        if not isinstance(head, bytes):
            continue
        uid, msgid = UID_RE.search(head), MSGID_RE.search(head)
        if uid and msgid:
            ids[int(uid.group(1))] = msgid.group(1).decode()
    return ids


def _fetch_body(imap: t.Any, uid: int) -> tuple[bytes, time.struct_time | None] | None:
    typ, data = imap.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[])")
    if typ != "OK":
        raise BackupError(f"IMAP FETCH of UID {uid} failed: {data}")
    for item in data:
        if isinstance(item, tuple):
            return item[1], imaplib.Internaldate2tuple(item[0])
    return None  # the message was expunged between the search and the fetch


def sync_mailbox(
    imap: t.Any,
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

    try:
        for folder in folders:
            typ, _ = imap.select(quote_mailbox(folder.name), readonly=True)
            if typ != "OK":
                logger.warning("Can't open folder %s, skipping", folder.display)
                continue
            validity = int(imap.response("UIDVALIDITY")[1][0])
            fstate = state.folder(folder.name)
            if fstate["uidvalidity"] != validity:
                # UIDs were renumbered. Start over: message ids prevent duplicates.
                fstate.update(uidvalidity=validity, last_uid=0)
            typ, data = imap.uid("SEARCH", None, f"UID {fstate['last_uid'] + 1}:*")
            uids = sorted(u for u in map(int, data[0].split()) if u > fstate["last_uid"])
            stats.per_folder[folder.display] = 0
            logger.info("%s: %d message(s) to look at", folder.display, len(uids))

            out = None if dry_run else open(mail_dir / folder.filename, "ab")
            try:
                for start in range(0, len(uids), FETCH_BATCH):
                    batch = uids[start : start + FETCH_BATCH]
                    ids = _fetch_ids(imap, batch)
                    for uid in batch:
                        msgid = ids.get(uid)
                        if msgid is not None and msgid in seen:
                            stats.duplicates += 1
                        elif dry_run:
                            seen.add(msgid or f"uid{uid}")
                            stats.new += 1
                            stats.per_folder[folder.display] += 1
                        else:
                            got = _fetch_body(imap, uid)
                            if got is None:
                                logger.warning("%s: UID %d vanished, skipping", folder.display, uid)
                            else:
                                assert out is not None
                                out.write(mbox_entry(*got))
                                if msgid is not None:
                                    seen.add(msgid)
                                fstate["count"] += 1
                                stats.new += 1
                                stats.per_folder[folder.display] += 1
                                state.data["dirty"] = True
                                since_save += 1
                        if not dry_run:
                            fstate["last_uid"] = uid
                        if since_save >= STATE_SAVE_EVERY:
                            _checkpoint(out, state)
                            since_save = 0
                        if time.monotonic() - last_log > progress_seconds:
                            logger.info("%s: %d new so far", folder.display, stats.new)
                            last_log = time.monotonic()
            finally:
                if out is not None:
                    _checkpoint(out, state)
                    since_save = 0
                    out.close()
    except (imaplib.IMAP4.error, OSError) as e:
        raise BackupError(
            f"IMAP connection failed: {e}. Progress is saved; rerun to resume "
            "(Google caps IMAP downloads at about 2.5 GB/day)."
        ) from e
    return stats


def _checkpoint(out: t.BinaryIO, state: State) -> None:
    out.flush()
    os.fsync(out.fileno())
    state.save()


def connect(config: Config, secrets: Secrets) -> imaplib.IMAP4_SSL:
    password = secrets.resolve(config.password)
    try:
        imap = imaplib.IMAP4_SSL(
            config.host, timeout=IMAP_TIMEOUT_SECONDS, ssl_context=ssl.create_default_context()
        )
        imap.login(secrets.resolve(config.user), password)
    except imaplib.IMAP4.error as e:
        raise BackupError(
            f"Gmail login failed: {e}. Use an app password, and check IMAP is enabled."
        ) from e
    except OSError as e:
        raise BackupError(f"Can't connect to {config.host}: {e}") from e
    return imap


def list_folders(imap: t.Any, config: Config) -> list[Folder]:
    typ, data = imap.list()
    if typ != "OK":
        raise BackupError(f"IMAP LIST failed: {data}")
    folders = plan_folders(data, config.include_spam_trash, config.exclude)
    if not folders:
        raise BackupError("No folders to back up")
    return folders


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
        "account": secrets.resolve(config.user),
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


def cmd_folders(config: Config, secrets: Secrets) -> int:
    imap = connect(config, secrets)
    try:
        folders = list_folders(imap, config)
    finally:
        imap.logout()
    print("Backed up in this order; each message is kept in the first folder that has it:")
    for i, f in enumerate(folders, 1):
        print(f"  {i:2}. {f.display:40} -> {f.filename}")
    return 0


def cmd_run(config: Config, state: State, secrets: Secrets, state_dir: Path, args) -> int:
    check_tools(config)
    imap = connect(config, secrets)
    try:
        folders = list_folders(imap, config)
        stats = sync_mailbox(imap, folders, state, state_dir / "mail", dry_run=args.dry_run)
    finally:
        imap.logout()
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


if __name__ == "__main__":
    sys.exit(main())
