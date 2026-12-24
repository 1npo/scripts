#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Encrypted, incremental backups of a NAS share to one or more restic repositories.

Test: tests/python/test_backup_nas.py
Run:  uv run tests/python/test_backup_nas.py   (from the repo root)

restic splits files into chunks, encrypts them (contents, names, sizes and folder
structure), and uploads only chunks a repository doesn't already have. This script
wraps restic for an unattended daily job:

    init            Create every repository in the config (skips ones that exist)
    run             Back up, apply retention, prune/check when due, email a summary
    status          Latest snapshot and size of each repository
    restic          Run any restic command against one repository, credentials loaded
    example-config  Print a commented example config

`run` refuses to back up anything if the source looks missing: it must be a mount
point, contain the sentinel file, and not have lost more than `max_file_drop_percent`
of its files since the last snapshot. Use `run --allow-mass-delete` to back up a large
deletion on purpose, and `run --dry-run` to see what would happen without writing.

Requirements: Python 3.11+, restic 0.17+, pass (with an unlocked gpg-agent), and
ssh-agent with each SFTP repository's key loaded.

Config:  ~/.config/backup-nas/config.toml   (`example-config` prints one)
State:   ~/.local/state/backup-nas/state.json (last prune/check, size alerts)

Any config string written as "pass:<entry>" is replaced at runtime with the first line
of `pass show <entry>`, so the config holds no secrets and can live in a public repo.


SETUP
-----
1. Install restic 0.17+ (Debian 13: `apt install restic`).
2. Put the secrets in pass, for example:
       pass insert backup-nas/restic-password
       pass insert backup-nas/hetzner/repository   # sftp:backup-nas-hetzner:restic
       pass insert backup-nas/email/from
       pass insert backup-nas/email/to
   Keep a copy of the restic password somewhere off this machine: without it the
   backups can never be decrypted.
3. Set up the destination. For a Hetzner Storage Box (account, sub-account, snapshots,
   SSH key, ~/.ssh/config alias), follow docs/hetzner-storage-box.md in this repo:
   https://github.com/1npo/scripts/blob/main/docs/hetzner-storage-box.md
   Load each SFTP repository's key into ssh-agent after every boot:
       ssh-add ~/.ssh/id_hetzner_backup
4. Mount the share read-only (fstab or systemd automount), then create the sentinel
   from a machine with write access:  touch /path/to/share/.sentinel
5. Write the config, then:
       backup_nas.py init
       backup_nas.py run --dry-run
       backup_nas.py run            # the first upload can take days; rerun to resume
6. Schedule `backup_nas.py run` daily with a systemd user timer. The service needs
   SSH_AUTH_SOCK set to the agent's socket and TimeoutStartSec=infinity.


RESTORE
-------
List snapshots, then browse or restore from one:

    backup_nas.py restic hetzner snapshots
    backup_nas.py restic hetzner ls latest /mnt/net/apothiki/media/Photos
    backup_nas.py restic hetzner restore latest --target /tmp/restore \\
        --include /mnt/net/apothiki/media/Photos
    backup_nas.py restic hetzner mount /tmp/browse      # every snapshot as a folder

From a new machine with nothing but the password: install restic, recreate the SSH key
and alias (or log in with the Hetzner password), then run restic directly with
RESTIC_REPOSITORY and RESTIC_PASSWORD set.
"""

import argparse
import datetime as dt
import fcntl
import json
import logging
import os
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import tomllib
import typing as t
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

logger = logging.getLogger(__name__)

MIN_PYTHON = (3, 11)
MIN_RESTIC = (0, 17, 0)
RESTIC_EXIT_NO_REPO = 10  # restic 0.17+: "repository does not exist"
RESTIC_EXIT_INCOMPLETE = 3  # snapshot created, but some files couldn't be read
SNAPSHOT_TAG = "backup-nas"
PROGRESS_LOG_SECONDS = 600

XDG_CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
XDG_STATE_HOME = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
DEFAULT_CONFIG_PATH = XDG_CONFIG_HOME / "backup-nas" / "config.toml"
DEFAULT_STATE_DIR = XDG_STATE_HOME / "backup-nas"

EXAMPLE_CONFIG = """\
# backup-nas config. Strings written as "pass:<entry>" are read from `pass` at runtime.

[source]
path = "/mnt/net/nas/media"
# A file that must exist at the top of `path`. Its absence means the share isn't mounted.
sentinel = ".sentinel"
# Abort before backing up if the file count dropped by more than this since the last snapshot.
max_file_drop_percent = 10

[restic]
password = "pass:backup-nas/restic-password"
# How long to wait for `pass` before giving up (a locked gpg-agent would hang forever).
pass_timeout_seconds = 30

[retention]
keep_daily = 7
keep_weekly = 4
keep_monthly = 6

[schedule]
# Day of the month to prune (frees space from forgotten snapshots) and to check
# integrity. A missed day runs at the next opportunity that month.
prune_day = 1
check_day = 15
check_read_subset = "5%"

[size_alerts]
# Decimal units, like storage providers bill: 1 TB = 1000 GB.
warn_tb = 4.5
alert_tb = 5.0
# Past alert_tb, alert again every this many GB of growth.
step_gb = 10

[email]
enabled = true
host = "127.0.0.1"
port = 1025
starttls = true
# Proton Bridge uses a self-signed certificate.
verify_tls = false
username = "pass:backup-nas/email/from"
password = "pass:proton-bridge-smtp"
from = "pass:backup-nas/email/from"
to = "pass:backup-nas/email/to"

# One block per destination. They're backed up in this order, one at a time.
[[repos]]
name = "hetzner"
repository = "pass:backup-nas/hetzner/repository"
# Optional. Checked to be loaded in ssh-agent (via its .pub) before using the repo.
ssh_key = "~/.ssh/id_hetzner_backup"
"""


class BackupError(Exception):
    """A failure that stops the current operation."""


class AbortRun(BackupError):
    """A failure that stops the whole run before any repository is written."""


# --------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------


def run_cmd(
    args: list[str],
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. Every external call goes through here."""
    logger.debug("Running: %s", " ".join(args))
    proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise BackupError(f"`{' '.join(args[:2])}` failed: {proc.stderr.strip()}")
    return proc


def stream_cmd(args: list[str], env: dict[str, str]) -> t.Generator[str, None, int]:
    """Yield a command's stdout lines as they arrive, then return its exit code."""
    logger.debug("Streaming: %s", " ".join(args))
    # stderr goes to a file: a full stderr pipe would block restic while we read stdout.
    with tempfile.TemporaryFile("w+") as stderr:
        proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=stderr, text=True)
        assert proc.stdout is not None
        for line in proc.stdout:
            yield line.rstrip("\n")
        code = proc.wait()
        stderr.seek(0)
        for err_line in stderr.read().strip().splitlines():
            logger.warning("%s: %s", args[0], err_line)
    return code


# --------------------------------------------------------------------------------------
# Config and secrets
# --------------------------------------------------------------------------------------


class Secrets:
    """Resolves "pass:<entry>" strings, once per entry per run."""

    def __init__(self, timeout: float):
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
            raise AbortRun(
                f"`pass show {entry}` timed out after {self.timeout:g}s. Is gpg-agent unlocked?"
            ) from None
        except FileNotFoundError:
            raise AbortRun("`pass` is not installed") from None
        if proc.returncode != 0:
            raise AbortRun(f"`pass show {entry}` failed: {proc.stderr.strip()}")
        lines = proc.stdout.splitlines()
        if not lines or not lines[0]:
            raise AbortRun(f"pass entry '{entry}' is empty")
        return lines[0]


@dataclass
class Repo:
    name: str
    repository: str  # may be a pass: reference
    ssh_key: Path | None = None


@dataclass
class Config:
    source_path: Path
    sentinel: str
    max_file_drop_percent: float
    password: str
    pass_timeout: float
    keep_daily: int
    keep_weekly: int
    keep_monthly: int
    prune_day: int
    check_day: int
    check_read_subset: str
    warn_bytes: int
    alert_bytes: int
    step_bytes: int
    email: dict[str, t.Any]
    repos: list[Repo] = field(default_factory=list)

    def repo(self, name: str) -> Repo:
        for repo in self.repos:
            if repo.name == name:
                return repo
        names = ", ".join(r.name for r in self.repos)
        raise BackupError(f"No repo named '{name}' in the config (have: {names})")


def load_config(path: Path) -> Config:
    if not path.exists():
        raise BackupError(f"Config not found: {path}. Run `example-config` to create one.")
    with path.open("rb") as f:
        raw = tomllib.load(f)
    try:
        source = raw["source"]
        restic = raw["restic"]
        retention = raw.get("retention", {})
        schedule = raw.get("schedule", {})
        sizes = raw.get("size_alerts", {})
        repos = [
            Repo(
                name=r["name"],
                repository=r["repository"],
                ssh_key=Path(r["ssh_key"]).expanduser() if r.get("ssh_key") else None,
            )
            for r in raw["repos"]
        ]
        config = Config(
            source_path=Path(source["path"]),
            sentinel=source.get("sentinel", ".sentinel"),
            max_file_drop_percent=float(source.get("max_file_drop_percent", 10)),
            password=restic["password"],
            pass_timeout=float(restic.get("pass_timeout_seconds", 30)),
            keep_daily=int(retention.get("keep_daily", 7)),
            keep_weekly=int(retention.get("keep_weekly", 4)),
            keep_monthly=int(retention.get("keep_monthly", 6)),
            prune_day=int(schedule.get("prune_day", 1)),
            check_day=int(schedule.get("check_day", 15)),
            check_read_subset=str(schedule.get("check_read_subset", "5%")),
            warn_bytes=int(float(sizes.get("warn_tb", 4.5)) * 10**12),
            alert_bytes=int(float(sizes.get("alert_tb", 5.0)) * 10**12),
            step_bytes=int(float(sizes.get("step_gb", 10)) * 10**9),
            email=raw.get("email", {"enabled": False}),
            repos=repos,
        )
    except KeyError as e:
        raise BackupError(f"Config {path} is missing required key {e}") from None
    if not config.repos:
        raise BackupError(f"Config {path} has no [[repos]]")
    names = [r.name for r in config.repos]
    if len(set(names)) != len(names):
        raise BackupError(f"Config {path} has duplicate repo names")
    return config


# --------------------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------------------


class State:
    """Small JSON file of per-repo facts that must survive between runs."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, t.Any] = {"repos": {}}
        if path.exists():
            self.data = json.loads(path.read_text())
            self.data.setdefault("repos", {})

    def repo(self, name: str) -> dict[str, t.Any]:
        return self.data["repos"].setdefault(name, {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.path)


def monthly_due(last_run: str | None, day: int, today: dt.date) -> bool:
    """Due once per month, on `day` or the first run after it that month."""
    if today.day < day:
        return False
    if last_run is None:
        return True
    last = dt.date.fromisoformat(last_run)
    return (last.year, last.month) != (today.year, today.month)


def size_alerts(size: int, repo_state: dict[str, t.Any], config: Config) -> list[str]:
    """Return alert messages to send for this repo size, and record them in repo_state.

    One warning when crossing warn_bytes, one alert at alert_bytes, then one more per
    step_bytes of growth. Dropping below warn_bytes resets everything.
    """
    alerts = repo_state.setdefault("size_alerts", {"warned": False, "step": None})
    if size < config.warn_bytes:
        alerts.update(warned=False, step=None)
        return []
    if size < config.alert_bytes:
        alerts["step"] = None
        if alerts["warned"]:
            return []
        alerts["warned"] = True
        return [f"Repository size {fmt_bytes(size)} passed the warning level of {fmt_bytes(config.warn_bytes)}."]
    alerts["warned"] = True
    step = (size - config.alert_bytes) // config.step_bytes
    if alerts["step"] is not None and step <= alerts["step"]:
        return []
    alerts["step"] = step
    if step == 0:
        return [f"Repository size {fmt_bytes(size)} reached the alert level of {fmt_bytes(config.alert_bytes)}."]
    over = size - config.alert_bytes
    return [f"Repository size {fmt_bytes(size)} is {fmt_bytes(over)} past the alert level of {fmt_bytes(config.alert_bytes)}."]


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000
    raise AssertionError("unreachable")


# --------------------------------------------------------------------------------------
# restic
# --------------------------------------------------------------------------------------


def restic_version() -> tuple[int, ...]:
    try:
        proc = run_cmd(["restic", "version"])
    except FileNotFoundError:
        raise AbortRun("restic is not installed") from None
    match = re.search(r"restic (\d+)\.(\d+)\.(\d+)", proc.stdout)
    if not match:
        raise AbortRun(f"Couldn't read the restic version from: {proc.stdout.strip()}")
    return tuple(int(x) for x in match.groups())


class Restic:
    """restic commands against one repository."""

    def __init__(self, repo: Repo, repository: str, password: str):
        self.repo = repo
        self.repository = repository
        self.env = {**os.environ, "RESTIC_REPOSITORY": repository, "RESTIC_PASSWORD": password}

    def args(self, *args: str) -> list[str]:
        cmd = ["restic"]
        if self.repository.startswith("sftp:"):
            # Never let ssh fall back to an interactive password prompt.
            cmd += ["-o", "sftp.args=-oBatchMode=yes"]
        return cmd + list(args)

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        proc = run_cmd(self.args(*args), env=self.env)
        if check and proc.returncode != 0:
            raise BackupError(f"[{self.repo.name}] restic {args[0]} failed: {proc.stderr.strip()}")
        return proc

    def exists(self) -> bool:
        proc = self.run("cat", "config", check=False)
        if proc.returncode == 0:
            return True
        if proc.returncode == RESTIC_EXIT_NO_REPO:
            return False
        raise BackupError(f"[{self.repo.name}] couldn't open repository: {proc.stderr.strip()}")

    def latest_snapshot(self) -> dict[str, t.Any] | None:
        proc = self.run("snapshots", "--json", "--latest", "1", "--tag", SNAPSHOT_TAG)
        snapshots = json.loads(proc.stdout or "[]")
        return snapshots[-1] if snapshots else None

    def size(self) -> int:
        proc = self.run("stats", "--json", "--mode", "raw-data")
        return int(json.loads(proc.stdout)["total_size"])

    def backup(self, source: Path, dry_run: bool) -> dict[str, t.Any]:
        args = self.args("backup", "--json", "--skip-if-unchanged", "--tag", SNAPSHOT_TAG, str(source))
        if dry_run:
            args.insert(args.index("backup") + 1, "--dry-run")
        summary: dict[str, t.Any] = {}
        errors = 0
        last_progress = dt.datetime.now()
        gen = stream_cmd(args, self.env)
        while True:
            try:
                line = next(gen)
            except StopIteration as stop:
                code = stop.value
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = msg.get("message_type")
            if kind == "summary":
                summary = msg
            elif kind == "error":
                errors += 1
                logger.warning("[%s] %s: %s", self.repo.name, msg.get("item"), msg.get("error", {}).get("message"))
            elif kind == "status" and (dt.datetime.now() - last_progress).total_seconds() >= PROGRESS_LOG_SECONDS:
                last_progress = dt.datetime.now()
                logger.info(
                    "[%s] %.1f%% (%s of %s)",
                    self.repo.name,
                    100 * msg.get("percent_done", 0),
                    fmt_bytes(msg.get("bytes_done", 0)),
                    fmt_bytes(msg.get("total_bytes", 0)),
                )
        if code not in (0, RESTIC_EXIT_INCOMPLETE):
            raise BackupError(f"[{self.repo.name}] backup failed with exit code {code}")
        summary["incomplete"] = code == RESTIC_EXIT_INCOMPLETE
        summary["read_errors"] = errors
        return summary

    def diff(self, old: str, new: str) -> dict[str, t.Any]:
        proc = self.run("diff", "--json", old, new)
        for line in proc.stdout.splitlines():
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("message_type") == "statistics":
                return msg
        return {}

    def forget(self, config: Config) -> int:
        proc = self.run(
            "forget",
            "--json",
            "--tag", SNAPSHOT_TAG,
            "--keep-daily", str(config.keep_daily),
            "--keep-weekly", str(config.keep_weekly),
            "--keep-monthly", str(config.keep_monthly),
        )
        groups = json.loads(proc.stdout or "[]")
        return sum(len(g.get("remove") or []) for g in groups)

    def prune(self) -> None:
        self.run("prune")

    def check(self, subset: str) -> None:
        self.run("check", f"--read-data-subset={subset}")


# --------------------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------------------


def check_versions() -> None:
    if sys.version_info < MIN_PYTHON:
        raise AbortRun(f"Python {'.'.join(map(str, MIN_PYTHON))}+ is required")
    version = restic_version()
    if version < MIN_RESTIC:
        raise AbortRun(
            f"restic {'.'.join(map(str, MIN_RESTIC))}+ is required, found {'.'.join(map(str, version))}"
        )


def check_source(config: Config) -> None:
    """The share must be mounted and contain the sentinel.

    The sentinel is checked first: looking inside the path triggers an automount.
    """
    path = config.source_path
    sentinel = path / config.sentinel
    if not sentinel.exists():
        raise AbortRun(f"Sentinel {sentinel} is missing. Is the share mounted?")
    if not os.path.ismount(path):
        raise AbortRun(f"{path} is not a mount point")


def count_files(path: Path) -> int:
    count = 0
    for _, _, files in os.walk(path, onerror=_walk_error):
        count += len(files)
    return count


def _walk_error(err: OSError) -> None:
    raise AbortRun(f"Couldn't read {err.filename}: {err.strerror}")


def check_file_drop(current: int, previous: int | None, max_drop_percent: float) -> str | None:
    """Return a reason to abort if too many files disappeared, else None."""
    if not previous:
        return None
    drop = 100 * (previous - current) / previous
    if drop > max_drop_percent:
        return (
            f"The source has {current} files, {drop:.1f}% fewer than the {previous} in the last "
            f"snapshot (limit {max_drop_percent:g}%)."
        )
    return None


def ssh_key_loaded(key: Path) -> bool:
    pub = Path(f"{key}.pub")
    if not pub.exists():
        raise BackupError(f"Public key {pub} not found")
    fingerprint = run_cmd(["ssh-keygen", "-lf", str(pub)], check=True).stdout.split()[1]
    agent = run_cmd(["ssh-add", "-l"])
    return agent.returncode == 0 and fingerprint in agent.stdout


def disk_usage(repository: str) -> tuple[int, int] | None:
    """(used, total) bytes of the disk holding an SFTP repository, from `df` over SSH.

    Returns None if the repository isn't `sftp:host:path` or the server can't run df.
    """
    scheme, _, rest = repository.partition(":")
    host, sep, _ = rest.partition(":")
    if scheme != "sftp" or not sep or rest.startswith("//"):
        return None
    try:
        proc = run_cmd(["ssh", "-o", "BatchMode=yes", host, "df", "-m"], timeout=60)
        if proc.returncode != 0:
            return None
        fields = proc.stdout.splitlines()[-1].split()
        return int(fields[2]) * 2**20, int(fields[1]) * 2**20
    except (subprocess.TimeoutExpired, IndexError, ValueError):
        return None


# --------------------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------------------


class Mailer:
    def __init__(self, settings: dict[str, t.Any], secrets: Secrets):
        self.settings = settings
        self.secrets = secrets

    def send(self, subject: str, body: str) -> None:
        s = self.settings
        if not s.get("enabled", False):
            logger.info("Email disabled; would have sent: %s", subject)
            return
        try:
            sender = self.secrets.resolve(s["from"])
            msg = EmailMessage()
            msg["Subject"] = f"[backup-nas] {subject}"
            msg["From"] = sender
            msg["To"] = self.secrets.resolve(s["to"])
            msg.set_content(body)
            with smtplib.SMTP(s.get("host", "127.0.0.1"), int(s.get("port", 25)), timeout=60) as smtp:
                if s.get("starttls", True):
                    context = ssl.create_default_context()
                    if not s.get("verify_tls", True):
                        context.check_hostname = False
                        context.verify_mode = ssl.CERT_NONE
                    smtp.starttls(context=context)
                if s.get("username"):
                    smtp.login(self.secrets.resolve(s["username"]), self.secrets.resolve(s["password"]))
                smtp.send_message(msg)
            logger.info("Sent email: %s", subject)
        except Exception as e:  # noqa: BLE001 - a failed email must never hide the real failure
            logger.error("Couldn't send email '%s': %s", subject, e)


# --------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------


@dataclass
class RepoResult:
    name: str
    lines: list[str] = field(default_factory=list)
    changed: bool = False
    failed: bool = False
    alerts: list[str] = field(default_factory=list)


def open_repo(repo: Repo, config: Config, secrets: Secrets) -> Restic:
    return Restic(repo, secrets.resolve(repo.repository), secrets.resolve(config.password))


def cmd_run(
    config: Config,
    state: State,
    secrets: Secrets,
    mailer: Mailer,
    args: argparse.Namespace,
    today: dt.date | None = None,
) -> int:
    today = today or dt.date.today()
    try:
        check_versions()
        secrets.resolve(config.password)  # fail fast if pass can't unlock
        check_source(config)
        file_count = count_files(config.source_path)
        logger.info("Source %s has %d files", config.source_path, file_count)

        # Read-only pass over every repo before anything is written to any of them.
        ready: list[tuple[Restic, dict[str, t.Any] | None]] = []
        skipped: list[str] = []
        for repo in config.repos:
            try:
                if repo.ssh_key and not ssh_key_loaded(repo.ssh_key):
                    skipped.append(f"{repo.name}: SSH key not loaded. Run: ssh-add {repo.ssh_key}")
                    continue
                restic = open_repo(repo, config, secrets)
                if not restic.exists():
                    skipped.append(f"{repo.name}: repository doesn't exist. Run: backup_nas.py init")
                    continue
                latest = restic.latest_snapshot()
            except AbortRun:
                raise
            except BackupError as e:
                skipped.append(f"{repo.name}: {e}")
                continue
            previous = (latest or {}).get("summary", {}).get("total_files_processed")
            reason = check_file_drop(file_count, previous, config.max_file_drop_percent)
            if reason and not args.allow_mass_delete:
                raise AbortRun(
                    f"[{repo.name}] {reason} Nothing was backed up to any repository. If the "
                    "deletion is intended, rerun with --allow-mass-delete."
                )
            ready.append((restic, latest))
    except (AbortRun, BackupError) as e:
        logger.error("Run aborted: %s", e)
        if not args.dry_run:
            mailer.send("Backup aborted", f"The backup run was aborted before writing anything.\n\n{e}\n")
        return 1

    for message in skipped:
        logger.error("Skipped %s", message)
    if skipped and not args.dry_run:
        mailer.send("Repository skipped", "These repositories were not backed up:\n\n" + "\n".join(skipped) + "\n")

    results: list[RepoResult] = []
    seeding = False
    for restic, latest in ready:
        if latest is None and seeding:
            logger.info("[%s] waiting for an earlier repository's first upload to finish", restic.repo.name)
            continue
        result = backup_repo(restic, latest, config, state.repo(restic.repo.name), today, args.dry_run)
        results.append(result)
        if latest is None and result.failed:
            seeding = True
        if not args.dry_run:
            state.save()

    if args.dry_run:
        for result in results:
            for line in result.lines:
                logger.info("[dry run] %s: %s", result.name, line)
        return 0

    failed = [r for r in results if r.failed]
    alerts = [f"{r.name}: {a}" for r in results for a in r.alerts]
    report = "\n\n".join(f"{r.name}\n" + "\n".join(f"  {line}" for line in r.lines) for r in results)
    if failed:
        mailer.send("Backup failed", report + "\n")
    elif alerts:
        mailer.send("Size alert", "\n".join(alerts) + "\n\n" + report + "\n")
    elif any(r.changed for r in results):
        mailer.send("Daily summary", report + "\n")
    return 1 if failed or skipped else 0


def backup_repo(
    restic: Restic,
    latest: dict[str, t.Any] | None,
    config: Config,
    repo_state: dict[str, t.Any],
    today: dt.date,
    dry_run: bool,
) -> RepoResult:
    result = RepoResult(restic.repo.name)
    try:
        summary = restic.backup(config.source_path, dry_run)
        new_id = summary.get("snapshot_id")
        result.lines.append(
            f"new files {summary.get('files_new', 0)}, changed {summary.get('files_changed', 0)}, "
            f"uploaded {fmt_bytes(summary.get('data_added', 0))}"
        )
        if summary.get("incomplete"):
            result.lines.append(f"WARNING: {summary['read_errors']} files couldn't be read (see the journal)")
            result.changed = True
        if dry_run:
            return result
        if new_id:
            result.changed = True
            repo_state["last_backup"] = dt.datetime.now().isoformat(timespec="seconds")
            if latest:
                stats = restic.diff(latest["id"], new_id)
                removed = stats.get("removed", {}).get("files", 0)
                result.lines.append(f"removed files {removed}")
        else:
            result.lines.append("no changes, no snapshot created")

        removed_snapshots = restic.forget(config)
        if removed_snapshots:
            result.lines.append(f"forgot {removed_snapshots} old snapshots")

        if monthly_due(repo_state.get("last_prune"), config.prune_day, today):
            before = restic.size()
            restic.prune()
            after = restic.size()
            repo_state["last_prune"] = today.isoformat()
            result.lines.append(f"pruned {fmt_bytes(max(before - after, 0))}")
            if before > after:
                result.changed = True

        if monthly_due(repo_state.get("last_check"), config.check_day, today):
            restic.check(config.check_read_subset)
            repo_state["last_check"] = today.isoformat()
            result.lines.append(f"integrity check passed (read {config.check_read_subset})")

        size = restic.size()
        result.lines.append(f"repository size {fmt_bytes(size)}")
        result.alerts = size_alerts(size, repo_state, config)
    except BackupError as e:
        logger.error("%s", e)
        result.failed = True
        result.lines.append(f"FAILED: {e}")
    return result


def cmd_init(config: Config, secrets: Secrets) -> int:
    check_versions()
    status = 0
    for repo in config.repos:
        restic = open_repo(repo, config, secrets)
        try:
            if restic.exists():
                logger.info("[%s] already initialized", repo.name)
                continue
            restic.run("init")
            logger.info("[%s] initialized", repo.name)
        except BackupError as e:
            logger.error("%s", e)
            status = 1
    return status


def cmd_status(config: Config, state: State, secrets: Secrets) -> int:
    status = 0
    for repo in config.repos:
        restic = open_repo(repo, config, secrets)
        try:
            latest = restic.latest_snapshot()
            size = restic.size()
        except BackupError as e:
            print(f"{repo.name}: ERROR {e}")
            status = 1
            continue
        when = latest["time"][:19].replace("T", " ") if latest else "never"
        usage = disk_usage(restic.repository)
        if usage and usage[1]:
            used, total = usage
            disk = f"{fmt_bytes(used)} of {fmt_bytes(total)} used ({100 * used / total:.0f}%)"
        else:
            disk = "unavailable"
        repo_state = state.repo(repo.name)
        print(
            f"{repo.name}: last snapshot {when}, repository size {fmt_bytes(size)}, "
            f"disk {disk}, last prune {repo_state.get('last_prune', 'never')}, "
            f"last check {repo_state.get('last_check', 'never')}"
        )
    return status


def cmd_restic(config: Config, secrets: Secrets, name: str, restic_args: list[str]) -> t.NoReturn:
    restic = open_repo(config.repo(name), config, secrets)
    if restic_args[:1] == ["--"]:
        restic_args = restic_args[1:]
    args = restic.args(*restic_args)
    os.execvpe(args[0], args, restic.env)


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Encrypted, incremental NAS backups with restic.")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG_PATH, help="config file")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="state directory")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every command")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create every repository in the config")
    run = sub.add_parser("run", help="back up, apply retention, prune/check when due")
    run.add_argument("--dry-run", action="store_true", help="check everything and write nothing")
    run.add_argument("--allow-mass-delete", action="store_true", help="back up even if many files vanished")
    sub.add_parser("status", help="latest snapshot and size of each repository")
    restic = sub.add_parser("restic", help="run a restic command against one repository")
    restic.add_argument("repo", help="repository name from the config")
    restic.add_argument("restic_args", nargs=argparse.REMAINDER, help="arguments for restic")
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
        config = load_config(args.config)
        secrets = Secrets(config.pass_timeout)
        if args.command == "restic":
            cmd_restic(config, secrets, args.repo, args.restic_args)

        args.state_dir.mkdir(parents=True, exist_ok=True)
        with open(args.state_dir / "lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.error("Another backup_nas.py run is in progress")
                return 1
            state = State(args.state_dir / "state.json")
            if args.command == "init":
                return cmd_init(config, secrets)
            if args.command == "status":
                return cmd_status(config, state, secrets)
            if args.command == "run":
                return cmd_run(config, state, secrets, Mailer(config.email, secrets), args)
    except BackupError as e:
        logger.error("%s", e)
        return 1
    raise AssertionError(f"unhandled command {args.command}")


if __name__ == "__main__":
    sys.exit(main())
