#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Back up and restore pass password stores through your Bitwarden vault.

Test: tests/python/test_backup_pass.py
Run:  uv run tests/python/test_backup_pass.py   (from the repo root)

    backup_pass.py backup                    # back up this machine's store
    backup_pass.py backup --dry-run          # show whether it changed, write nothing
    backup_pass.py list                      # the stores in the vault and their versions
    backup_pass.py restore                   # restore this machine's newest backup
    backup_pass.py restore laptop --gpg-id you@example.com   # another machine's, on a new one

Each machine's store becomes one Bitwarden item, "pass store: <name>", with a .tar.gz of
its entries attached. The name is the machine's hostname unless you pass --name. The store
is $PASSWORD_STORE_DIR, or ~/.password-store, unless you pass --store (backup) or --to
(restore).

The entries in the archive are DECRYPTED, so that no machine's GPG key is needed to restore
them: Bitwarden's encryption is what protects them. Anyone who can open your vault can read
every password of every machine backed up. The plaintext archive is only written to
memory-backed storage ($XDG_RUNTIME_DIR, else /dev/shm) and deleted right after.

A new archive is uploaded only when the store has changed, and the newest 5 are kept
(--keep). Nothing is uploaded if any entry can't be decrypted.

restore encrypts every entry again with one GPG key: --gpg-id, else the key of the store
being replaced, else the key of your default store. If the target folder isn't empty it
needs --force, which first renames it to <folder>.bak-<time>. Entries are replaced, not
merged. If the old store used git, its history is kept and the restore is committed.

Not backed up: the store's git history, per-folder .gpg-id files, and files that aren't
entries, such as extensions.

Requirements: uv, pass, the Bitwarden CLI (bw) and Bitwarden Premium, which attachments
need. Run `bw login` once first. The script uses $BW_SESSION if it is set. Otherwise it
asks for your master password, and locks the vault again when it is done.
"""

import argparse
import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import typing as t
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)

ITEM_PREFIX = "pass store: "
BW_TIMEOUT_SECONDS = 300  # uploads can be slow
PASS_TIMEOUT_SECONDS = 300  # pinentry may be waiting for you
ENTRY_SUFFIX = ".txt"  # of the decrypted entries in an archive
STAMP_FORMAT = "%Y%m%d-%H%M%S"
DEFAULT_KEEP = 5
LOGIN = 1

Item = dict[str, t.Any]


class BackupError(Exception):
    pass


def default_store() -> Path:
    return Path(os.environ.get("PASSWORD_STORE_DIR") or "~/.password-store")


def default_name() -> str:
    return socket.gethostname().split(".")[0]


def list_entries(store: Path) -> list[str]:
    entries = []
    for path in store.rglob("*.gpg"):
        relative = path.relative_to(store)
        if path.is_file() and not any(part.startswith(".") for part in relative.parts):
            entries.append(relative.as_posix().removesuffix(".gpg"))
    return sorted(entries)


def store_hash(store: Path, entries: list[str]) -> str:
    """A hash of the entries' names and encrypted files, so that nothing needs decrypting."""
    digest = hashlib.sha256()
    for entry in entries:
        for part in (entry.encode(), (store / f"{entry}.gpg").read_bytes()):
            digest.update(len(part).to_bytes(8, "big") + part)
    return digest.hexdigest()[:16]


def run_pass(args: list[str], store: Path, stdin: bytes | None = None) -> bytes:
    env = {**os.environ, "PASSWORD_STORE_DIR": str(store)}
    env.pop("PASSWORD_STORE_KEY", None)  # would override the store's .gpg-id
    # Without this, pass commits to any git repository that happens to surround the store.
    env["GIT_CEILING_DIRECTORIES"] = str(store.parent)
    try:
        proc = subprocess.run(
            ["pass", *args],
            input=stdin,
            capture_output=True,
            env=env,
            timeout=PASS_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        raise BackupError("`pass` is not installed") from None
    except subprocess.TimeoutExpired:
        raise BackupError(f"`pass {args[0]}` timed out") from None
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()
        raise BackupError(f"`pass {args[0]} {args[-1]}` failed: {detail}")
    return proc.stdout


def make_archive(store: Path, entries: list[str]) -> bytes:
    """A .tar.gz of the decrypted entries."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for entry in entries:
            content = run_pass(["show", "--", entry], store)
            member = tarfile.TarInfo(entry + ENTRY_SUFFIX)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def read_archive(path: Path) -> dict[str, bytes]:
    """Entry names and contents. Nothing is extracted to disk."""
    entries = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            name = PurePosixPath(member.name)
            unsafe = name.is_absolute() or any(part.startswith(".") for part in name.parts)
            if unsafe or not member.isfile() or not member.name.endswith(ENTRY_SUFFIX):
                raise BackupError(f"Unexpected file in the archive: {member.name}")
            entries[member.name.removesuffix(ENTRY_SUFFIX)] = archive.extractfile(member).read()
    return entries


def memory_dir() -> str:
    """Where plaintext may be written: storage that never reaches a disk (swap aside)."""
    for folder in (os.environ.get("XDG_RUNTIME_DIR"), "/dev/shm"):
        if folder and os.path.isdir(folder) and os.access(folder, os.W_OK):
            return folder
    raise BackupError("No memory-backed folder: set XDG_RUNTIME_DIR")


def archive_name(name: str, digest: str, now: datetime) -> str:
    return f"{name}-{now:{STAMP_FORMAT}}-{digest}.tar.gz"


def archives(item: Item, name: str) -> list[Item]:
    """The item's attachments that this script made, oldest first."""
    pattern = re.compile(re.escape(name) + r"-\d{8}-\d{6}-[0-9a-f]{16}\.tar\.gz")
    found = [a for a in item.get("attachments") or [] if pattern.fullmatch(a["fileName"])]
    return sorted(found, key=lambda a: a["fileName"])


def version_of(attachment: Item, name: str) -> str:
    return attachment["fileName"].removeprefix(f"{name}-")[:15]


class Bitwarden:
    """The bw CLI. Secrets go to it on stdin and in the environment, never as arguments."""

    def __init__(self) -> None:
        self.session = os.environ.get("BW_SESSION")
        self.unlocked_here = False

    def run(self, *args: str, stdin: str | None = None, interactive: bool = False) -> str:
        command = f"bw {' '.join(args[:2])}"
        env = dict(os.environ)
        if self.session:
            env["BW_SESSION"] = self.session
        try:
            proc = subprocess.run(
                ["bw", *args, *([] if interactive else ["--nointeraction"])],
                input=stdin,
                stdout=subprocess.PIPE,
                stderr=None if interactive else subprocess.PIPE,  # the password prompt
                text=True,
                env=env,
                timeout=None if interactive else BW_TIMEOUT_SECONDS,
                check=False,
            )
        except FileNotFoundError:
            raise BackupError("The Bitwarden CLI (bw) is not installed") from None
        except subprocess.TimeoutExpired:
            raise BackupError(f"`{command}` timed out") from None
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()
            raise BackupError(f"`{command}` failed" + (f": {detail}" if detail else ""))
        return proc.stdout

    def send(self, *args: str, obj: Item) -> Item:
        encoded = base64.b64encode(json.dumps(obj).encode()).decode()
        return json.loads(self.run(*args, stdin=encoded))

    def unlock(self) -> None:
        status = json.loads(self.run("status"))["status"]
        if status == "unauthenticated":
            raise BackupError("Not logged in to Bitwarden. Run `bw login` first.")
        if status != "unlocked":
            if not sys.stdin.isatty():
                raise BackupError("The vault is locked. Set BW_SESSION, or run in a terminal.")
            self.session = self.run("unlock", "--raw", interactive=True).strip()
            self.unlocked_here = True

    def lock(self) -> None:
        if self.unlocked_here:
            self.run("lock")

    def sync(self) -> None:
        self.run("sync")

    def stores(self) -> dict[str, Item]:
        """The backup items in the vault, by store name."""
        found: dict[str, Item] = {}
        for item in json.loads(self.run("list", "items", "--search", ITEM_PREFIX.strip())):
            if not item["name"].startswith(ITEM_PREFIX):
                continue
            name = item["name"].removeprefix(ITEM_PREFIX)
            if name in found:
                raise BackupError(f'Several items are named "{item["name"]}". Keep one of them.')
            found[name] = item
        return found

    def create_item(self, name: str) -> Item:
        return self.send(
            "create", "item", obj={"type": LOGIN, "name": ITEM_PREFIX + name, "login": {}}
        )

    def attach(self, item: Item, path: Path) -> None:
        self.run("create", "attachment", "--file", str(path), "--itemid", item["id"])

    def download(self, item: Item, attachment: Item, path: Path) -> None:
        self.run(
            "get", "attachment", attachment["id"], "--itemid", item["id"], "--output", str(path)
        )

    def delete_attachment(self, item: Item, attachment: Item) -> None:
        self.run("delete", "attachment", attachment["id"], "--itemid", item["id"])

    def delete_item(self, item: Item) -> None:
        self.run("delete", "item", item["id"])


def backup(vault: Bitwarden, name: str, store: Path, keep: int, dry_run: bool) -> None:
    store = store.expanduser().resolve()
    entries = list_entries(store)
    if not entries:
        raise BackupError(f"No entries in {store}")
    digest = store_hash(store, entries)

    item = vault.stores().get(name)
    old = archives(item, name) if item else []
    if old and old[-1]["fileName"].endswith(f"-{digest}.tar.gz"):
        logger.info("%s: unchanged", name)
        return
    if dry_run:
        logger.info("%s: would upload %d entries from %s", name, len(entries), store)
        return

    filename = archive_name(name, digest, datetime.now(UTC))
    content = make_archive(store, entries)
    with tempfile.TemporaryDirectory(dir=memory_dir()) as tmp:
        path = Path(tmp) / filename
        path.write_bytes(content)
        created = item is None
        if item is None:
            item = vault.create_item(name)
        try:
            vault.attach(item, path)
        except BackupError:
            if created:  # don't leave an item with nothing in it
                vault.delete_item(item)
            raise
    logger.info("%s: uploaded %d entries as %s", name, len(entries), filename)

    # Only after the upload worked. The new archive counts towards `keep`.
    for attachment in old[: max(len(old) - keep + 1, 0)]:
        vault.delete_attachment(item, attachment)
        logger.info("%s: deleted old archive %s", name, attachment["fileName"])


def list_backups(vault: Bitwarden) -> None:
    stores = vault.stores()
    if not stores:
        logger.info("No backups in the vault")
    for name, item in sorted(stores.items()):
        print(name)
        for attachment in reversed(archives(item, name)):
            print(f"  {version_of(attachment, name)}  {attachment.get('sizeName', '')}".rstrip())


def read_gpg_ids(store: Path) -> list[str]:
    try:
        lines = (store / ".gpg-id").read_text().splitlines()
    except FileNotFoundError:
        return []
    return [line.split("#")[0].strip() for line in lines if line.split("#")[0].strip()]


def is_used(folder: Path) -> bool:
    return folder.exists() and (not folder.is_dir() or any(folder.iterdir()))


def commit_restore(store: Path, message: str) -> None:
    git = ["git", "-C", str(store)]
    for command in (["add", "-A"], ["commit", "-m", message]):
        proc = subprocess.run([*git, *command], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            logger.warning("Restored, but `git %s` failed: %s", command[0], proc.stderr.strip())
            return


def write_store(entries: dict[str, bytes], target: Path, gpg_ids: list[str], message: str) -> None:
    """Encrypt the entries into a new folder, then put it in the target's place.

    The target is untouched unless every entry was encrypted.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f"{target.name}.restore-", dir=target.parent))
    try:
        (staging / ".gpg-id").write_text("".join(f"{gpg_id}\n" for gpg_id in gpg_ids))
        for entry, content in entries.items():
            run_pass(["insert", "--multiline", "--force", "--", entry], staging, stdin=content)
        has_git = (target / ".git").is_dir()
        if has_git:
            shutil.copytree(target / ".git", staging / ".git", symlinks=True)
            if (target / ".gitattributes").is_file():
                shutil.copy2(target / ".gitattributes", staging)
        if is_used(target):
            aside = target.with_name(f"{target.name}.bak-{datetime.now(UTC):{STAMP_FORMAT}}")
            target.rename(aside)
            logger.info("Moved the old store to %s", aside)
        staging.rename(target)  # replaces an empty folder
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if has_git:
        commit_restore(target, message)


def restore(
    vault: Bitwarden,
    name: str,
    target: Path,
    version: str | None,
    gpg_ids: list[str] | None,
    force: bool,
) -> None:
    target = target.expanduser().resolve()
    if is_used(target) and not force:
        raise BackupError(f"{target} is not empty. --force moves it aside and restores.")
    gpg_ids = gpg_ids or read_gpg_ids(target) or read_gpg_ids(default_store().expanduser())
    if not gpg_ids:
        raise BackupError("No GPG key to encrypt the entries with. Pass --gpg-id.")

    stores = vault.stores()
    if name not in stores:
        raise BackupError(f'No backup named "{name}". Found: {", ".join(sorted(stores)) or "none"}')
    item = stores[name]
    found = archives(item, name)
    if version:
        found = [a for a in found if version_of(a, name) == version]
    if not found:
        raise BackupError(f'"{name}" has no such version. See `backup_pass.py list`.')

    with tempfile.TemporaryDirectory(dir=memory_dir()) as tmp:
        path = Path(tmp) / found[-1]["fileName"]
        vault.download(item, found[-1], path)
        entries = read_archive(path)
    write_store(entries, target, gpg_ids, f"Restore {name} from {version_of(found[-1], name)}")
    logger.info("Restored %d entries from %s to %s", len(entries), name, target)


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Back up and restore pass stores with Bitwarden.")
    commands = parser.add_subparsers(dest="command", required=True)

    up = commands.add_parser("backup", help="back up this machine's store")
    up.add_argument("--name", default=default_name(), help="default: the hostname (%(default)s)")
    up.add_argument("--store", type=Path, default=default_store(), help="default: %(default)s")
    up.add_argument(
        "--keep", type=positive, default=DEFAULT_KEEP, help="versions kept (default: %(default)s)"
    )
    up.add_argument("-n", "--dry-run", action="store_true", help="write nothing")

    commands.add_parser("list", help="list the backups in the vault")

    down = commands.add_parser("restore", help="restore a backup to a local store")
    down.add_argument(
        "name", nargs="?", default=default_name(), help="default: the hostname (%(default)s)"
    )
    down.add_argument("--to", type=Path, default=default_store(), help="default: %(default)s")
    down.add_argument("--version", help="as shown by list (default: the newest)")
    down.add_argument(
        "--gpg-id", action="append", help="key to encrypt with (repeatable)", metavar="ID"
    )
    down.add_argument("--force", action="store_true", help="move an existing store aside")
    return parser.parse_args(argv)


def run(vault: Bitwarden, args: argparse.Namespace) -> None:
    vault.unlock()
    try:
        vault.sync()
        if args.command == "backup":
            backup(vault, args.name, args.store, args.keep, args.dry_run)
        elif args.command == "list":
            list_backups(vault)
        else:
            restore(vault, args.name, args.to, args.version, args.gpg_id, args.force)
    finally:
        vault.lock()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s [ %(levelname)-8s ] %(message)s")
    try:
        run(Bitwarden(), args)
    except (BackupError, OSError, tarfile.TarError) as e:
        logger.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
