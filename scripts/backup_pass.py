#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Back up pass password stores to your Bitwarden vault, one archive per store.

Test: tests/python/test_backup_pass.py
Run:  uv run tests/python/test_backup_pass.py   (from the repo root)

    backup_pass.py                                  # back up your default store
    backup_pass.py ~/.password-store ~/work-store   # back up several stores
    backup_pass.py ~/work-store --name work         # choose the name in Bitwarden
    backup_pass.py --dry-run                        # show what would change, write nothing

Each store becomes one Bitwarden item, "pass store: <name>", with a .tar.gz of the whole
store attached, including its git history. The name is the store's folder name without a
leading dot, so give --name to stores whose folders are named alike, on this machine or
another. Without arguments, the store is $PASSWORD_STORE_DIR, or ~/.password-store.

Nothing is decrypted: the files in the archive stay encrypted with your GPG key. Back up
that key separately, because the archive is useless without it.

A new archive is attached only when the store's files have changed, and the newest 5 are
kept (--keep). To restore one:

    bw list items --search "pass store: <name>"      # the item's id and attachment names
    bw get attachment <file name> --itemid <id> --output ./
    mkdir restored && tar -xzf <file name> -C restored

Requirements: uv, the Bitwarden CLI (bw) and Bitwarden Premium, which attachments need.
Run `bw login` once first. The script uses $BW_SESSION if it is set. Otherwise it asks for
your master password, and locks the vault again when it is done.
"""

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import typing as t
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

ITEM_PREFIX = "pass store: "
BW_TIMEOUT_SECONDS = 300  # uploads can be slow
DEFAULT_KEEP = 5
LOGIN = 1

Item = dict[str, t.Any]


class BackupError(Exception):
    pass


def default_store() -> Path:
    return Path(os.environ.get("PASSWORD_STORE_DIR") or "~/.password-store")


def store_name(store: Path) -> str:
    return store.expanduser().absolute().name.lstrip(".")


def check_store(store: Path) -> Path:
    resolved = store.expanduser().resolve()
    if not (resolved / ".gpg-id").is_file():
        raise BackupError(f"Not a pass store (no .gpg-id file): {store}")
    return resolved


def store_hash(store: Path) -> str:
    """A hash of the store's file names and contents. Git's own files don't count."""
    digest = hashlib.sha256()
    for path in sorted(store.rglob("*")):
        relative = path.relative_to(store)
        if ".git" in relative.parts:
            continue
        if path.is_symlink():
            content = os.readlink(path).encode()
        elif path.is_file():
            content = path.read_bytes()
        else:
            continue
        for part in (relative.as_posix().encode(), content):
            digest.update(len(part).to_bytes(8, "big") + part)
    return digest.hexdigest()[:16]


def write_archive(store: Path, target: Path) -> None:
    with tarfile.open(target, "w:gz") as archive:
        for child in sorted(store.iterdir()):
            archive.add(child, arcname=child.name)


def archive_name(name: str, digest: str, now: datetime) -> str:
    return f"{name}-{now:%Y%m%d-%H%M%S}-{digest}.tar.gz"


def archives(item: Item, name: str) -> list[Item]:
    """The item's attachments that this script made, oldest first."""
    pattern = re.compile(re.escape(name) + r"-\d{8}-\d{6}-[0-9a-f]{16}\.tar\.gz")
    found = [a for a in item.get("attachments") or [] if pattern.fullmatch(a["fileName"])]
    return sorted(found, key=lambda a: a["fileName"])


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

    def find_item(self, name: str) -> Item | None:
        title = ITEM_PREFIX + name
        found = json.loads(self.run("list", "items", "--search", title))
        matches = [item for item in found if item["name"] == title]
        if len(matches) > 1:
            raise BackupError(f'Several items are named "{title}". Keep one of them.')
        return matches[0] if matches else None

    def create_item(self, name: str) -> Item:
        return self.send(
            "create", "item", obj={"type": LOGIN, "name": ITEM_PREFIX + name, "login": {}}
        )

    def attach(self, item: Item, path: Path) -> None:
        self.run("create", "attachment", "--file", str(path), "--itemid", item["id"])

    def delete_attachment(self, item: Item, attachment: Item) -> None:
        self.run("delete", "attachment", attachment["id"], "--itemid", item["id"])

    def delete_item(self, item: Item) -> None:
        self.run("delete", "item", item["id"])


def backup_store(vault: Bitwarden, name: str, store: Path, keep: int, dry_run: bool) -> None:
    digest = store_hash(store)
    item = vault.find_item(name)
    old = archives(item, name) if item else []
    if old and old[-1]["fileName"].endswith(f"-{digest}.tar.gz"):
        logger.info("%s: unchanged", name)
        return
    if dry_run:
        logger.info("%s: would upload a new archive of %s", name, store)
        return

    filename = archive_name(name, digest, datetime.now(UTC))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / filename
        write_archive(store, path)
        created = item is None
        if item is None:
            item = vault.create_item(name)
        try:
            vault.attach(item, path)
        except BackupError:
            if created:  # don't leave an item with nothing in it
                vault.delete_item(item)
            raise
    logger.info("%s: uploaded %s", name, filename)

    # Only after the upload worked. The new archive counts towards `keep`.
    for attachment in old[: max(len(old) - keep + 1, 0)]:
        vault.delete_attachment(item, attachment)
        logger.info("%s: deleted old archive %s", name, attachment["fileName"])


def backup(vault: Bitwarden, stores: dict[str, Path], keep: int, dry_run: bool) -> int:
    stores = {name: check_store(store) for name, store in stores.items()}
    failed = 0
    vault.unlock()
    try:
        vault.sync()
        for name, store in stores.items():
            try:
                backup_store(vault, name, store, keep, dry_run)
            except (BackupError, OSError) as e:
                logger.error("%s: %s", name, e)
                failed += 1
    finally:
        vault.lock()
    return 1 if failed else 0


def named_stores(paths: list[Path], name: str | None) -> dict[str, Path]:
    if name is not None:
        if len(paths) != 1 or not name:
            raise BackupError("--name takes a non-empty name and works with one store")
        return {name: paths[0]}
    stores: dict[str, Path] = {}
    for path in paths:
        key = store_name(path)
        if key in stores:
            raise BackupError(f'Two stores are named "{key}". Back them up one by one with --name.')
        stores[key] = path
    return stores


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Back up pass stores to Bitwarden.")
    parser.add_argument(
        "stores", nargs="*", type=Path, metavar="STORE", help="default: your pass store"
    )
    parser.add_argument("--name", help="name in Bitwarden (one store only)")
    parser.add_argument(
        "--keep",
        type=positive,
        default=DEFAULT_KEEP,
        help=f"archives kept per store (default: {DEFAULT_KEEP})",
    )
    parser.add_argument("-n", "--dry-run", action="store_true", help="write nothing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s [ %(levelname)-8s ] %(message)s")
    try:
        stores = named_stores(args.stores or [default_store()], args.name)
        return backup(Bitwarden(), stores, args.keep, args.dry_run)
    except BackupError as e:
        logger.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
