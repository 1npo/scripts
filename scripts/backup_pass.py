#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Back up your pass password store to your Bitwarden vault, one secure note per entry.

Test: tests/python/test_backup_pass.py
Run:  uv run tests/python/test_backup_pass.py   (from the repo root)

    backup_pass.py             # create and update notes to match the store
    backup_pass.py --dry-run   # show what would change, write nothing
    backup_pass.py --prune     # also trash the notes of entries you removed from pass

Each entry is decrypted and saved as a secure note named after it, in the Bitwarden folder
"pass" (change it with --folder). The notes can be read without your GPG key: anyone who
can open your vault can read every entry. Nothing decrypted is written to disk or passed
as a command line argument.

Running again only writes what changed. A note that you edit in Bitwarden is overwritten.
Notes this script didn't create are never touched. Without --prune, the note of an entry
you removed or renamed in pass is kept. Trashed notes stay in Bitwarden's trash for 30 days.

A secure note holds about 7,000 bytes, so a longer entry is split into several notes,
"<entry> (part 1 of 3)" and so on: join their contents in order to restore it. An entry
that isn't UTF-8 text is saved as base64, marked by the field "pass-encoding: base64".

The store is $PASSWORD_STORE_DIR, or ~/.password-store.

Requirements: uv, pass and the Bitwarden CLI (bw). Run `bw login` once first. The script
uses $BW_SESSION if it is set. Otherwise it asks for your master password, and locks the
vault again when it is done.
"""

import argparse
import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
import typing as t
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_FOLDER = "pass"
PASS_TIMEOUT_SECONDS = 300  # pinentry may be waiting for you
BW_TIMEOUT_SECONDS = 120
# Bitwarden rejects notes over 10,000 characters once encrypted, which adds about a third.
NOTE_BYTES = 7000

SECURE_NOTE = 2
TEXT_FIELD = 0
HIDDEN_FIELD = 1
# Custom fields. ENTRY_FIELD marks a note as ours: notes without it are never touched.
ENTRY_FIELD = "pass-entry"
PART_FIELD = "pass-part"
HASH_FIELD = "pass-sha256"
ENCODING_FIELD = "pass-encoding"

Key = tuple[str, int]  # entry name, part number
Item = dict[str, t.Any]


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class Note:
    """What one secure note should hold."""

    entry: str
    part: int
    parts: int
    text: str
    digest: str  # of the whole entry
    encoding: str

    @property
    def key(self) -> Key:
        return self.entry, self.part

    @property
    def name(self) -> str:
        if self.parts == 1:
            return self.entry
        return f"{self.entry} (part {self.part} of {self.parts})"

    def fields(self) -> list[Item]:
        values = [
            (ENTRY_FIELD, self.entry, TEXT_FIELD),
            (PART_FIELD, str(self.part), TEXT_FIELD),
            (HASH_FIELD, self.digest, HIDDEN_FIELD),
            (ENCODING_FIELD, self.encoding, TEXT_FIELD),
        ]
        return [{"name": name, "value": value, "type": kind} for name, value, kind in values]


def store_dir() -> Path:
    return Path(os.environ.get("PASSWORD_STORE_DIR") or "~/.password-store").expanduser()


def list_entries(store: Path) -> list[str]:
    if not store.is_dir():
        raise BackupError(f"No password store at {store}")
    entries = []
    for path in store.rglob("*.gpg"):
        relative = path.relative_to(store)
        if path.is_file() and not any(part.startswith(".") for part in relative.parts[:-1]):
            entries.append(relative.as_posix().removesuffix(".gpg"))
    return sorted(entries)


def read_entry(entry: str) -> bytes:
    try:
        proc = subprocess.run(
            ["pass", "show", "--", entry],
            capture_output=True,
            timeout=PASS_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        raise BackupError("`pass` is not installed") from None
    except subprocess.TimeoutExpired:
        raise BackupError("`pass show` timed out") from None
    if proc.returncode != 0:
        raise BackupError(proc.stderr.decode(errors="replace").strip() or "`pass show` failed")
    return proc.stdout


def split_text(text: str, limit: int = NOTE_BYTES) -> list[str]:
    """Cut text into pieces of at most `limit` UTF-8 bytes, without cutting a character."""
    data = text.encode()
    pieces = []
    while len(data) > limit:
        end = limit
        while data[end] & 0xC0 == 0x80:  # a continuation byte
            end -= 1
        pieces.append(data[:end].decode())
        data = data[end:]
    pieces.append(data.decode())
    return pieces


def make_notes(entry: str, content: bytes) -> list[Note]:
    digest = hashlib.sha256(content).hexdigest()
    try:
        text, encoding = content.decode(), "utf-8"
    except UnicodeDecodeError:
        text, encoding = base64.b64encode(content).decode(), "base64"
    pieces = split_text(text)
    return [
        Note(entry, number, len(pieces), piece, digest, encoding)
        for number, piece in enumerate(pieces, 1)
    ]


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

    def items(self) -> list[Item]:
        return json.loads(self.run("list", "items"))

    def folder_id(self, name: str, create: bool) -> str | None:
        for folder in json.loads(self.run("list", "folders")):
            if folder["name"] == name and folder["id"]:
                return folder["id"]
        if not create:
            return None
        return self.send("create", "folder", obj={"name": name})["id"]

    def create(self, note: Note, folder_id: str | None) -> None:
        item = {
            "type": SECURE_NOTE,
            "secureNote": {"type": 0},
            "folderId": folder_id,
            "name": note.name,
            "notes": note.text,
            "fields": note.fields(),
        }
        self.send("create", "item", obj=item)

    def update(self, item: Item, note: Note) -> None:
        changed = {**item, "name": note.name, "notes": note.text, "fields": note.fields()}
        self.send("edit", "item", item["id"], obj=changed)

    def trash(self, item: Item) -> None:
        self.run("delete", "item", item["id"])


def field(item: Item, name: str) -> str | None:
    return next((f["value"] for f in item.get("fields") or [] if f["name"] == name), None)


def is_current(item: Item, note: Note) -> bool:
    # Trailing whitespace is ignored here in case Bitwarden trims it: the hash covers it.
    return (
        item["name"] == note.name
        and field(item, HASH_FIELD) == note.digest
        and (item.get("notes") or "").rstrip() == note.text.rstrip()
    )


@dataclass
class Plan:
    create: list[Note]
    update: list[tuple[Item, Note]]
    trash: list[Item]
    unchanged: int
    orphans: list[Item]  # notes of removed entries, kept because there's no --prune


def make_plan(notes: list[Note], items: list[Item], entries: list[str], prune: bool) -> Plan:
    """Compare the notes we want with the vault's. `entries` is everything in the store."""
    existing: dict[Key, Item] = {}
    extra: list[Item] = []
    for item in items:
        entry = field(item, ENTRY_FIELD)
        if entry is None:
            continue
        key = entry, int(field(item, PART_FIELD) or 1)
        if key in existing:
            extra.append(item)
        else:
            existing[key] = item

    plan = Plan([], [], [], 0, [])
    for note in notes:
        item = existing.pop(note.key, None)
        if item is None:
            plan.create.append(note)
        elif is_current(item, note):
            plan.unchanged += 1
        else:
            plan.update.append((item, note))

    read = {note.entry for note in notes}
    for item in [*existing.values(), *extra]:
        entry = field(item, ENTRY_FIELD)
        if entry in read:  # a duplicate, or a part the entry no longer needs
            plan.trash.append(item)
        elif entry not in entries:
            (plan.trash if prune else plan.orphans).append(item)
    return plan


def apply_plan(vault: Bitwarden, plan: Plan, folder: str, dry_run: bool) -> None:
    would = "Would " if dry_run else ""
    folder_id = None
    if plan.create and not dry_run:
        folder_id = vault.folder_id(folder, create=True)
    for note in plan.create:
        logger.info("%screate: %s", would, note.name)
        if not dry_run:
            vault.create(note, folder_id)
    for item, note in plan.update:
        logger.info("%supdate: %s", would, note.name)
        if not dry_run:
            vault.update(item, note)
    for item in plan.trash:
        logger.info("%strash: %s", would, item["name"])
        if not dry_run:
            vault.trash(item)
    for item in plan.orphans:
        logger.warning("No longer in pass, kept (--prune trashes it): %s", item["name"])


def backup(vault: Bitwarden, folder: str, prune: bool, dry_run: bool) -> int:
    store = store_dir()
    entries = list_entries(store)
    if not entries:
        raise BackupError(f"No entries in {store}")

    notes: list[Note] = []
    failed = 0
    for entry in entries:
        try:
            notes += make_notes(entry, read_entry(entry))
        except BackupError as e:
            logger.error("Could not read %s: %s", entry, e)
            failed += 1

    vault.unlock()
    try:
        vault.sync()
        plan = make_plan(notes, vault.items(), entries, prune)
        apply_plan(vault, plan, folder, dry_run)
    finally:
        vault.lock()

    logger.info(
        "%sCreated %d, updated %d, trashed %d, unchanged %d, unreadable %d",
        "Dry run. " if dry_run else "",
        len(plan.create),
        len(plan.update),
        len(plan.trash),
        plan.unchanged,
        failed,
    )
    return 1 if failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Back up your pass store to Bitwarden.")
    parser.add_argument(
        "--folder",
        default=DEFAULT_FOLDER,
        help=f"Bitwarden folder for new notes (default: {DEFAULT_FOLDER})",
    )
    parser.add_argument(
        "--prune", action="store_true", help="trash the notes of entries removed from pass"
    )
    parser.add_argument("-n", "--dry-run", action="store_true", help="write nothing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s [ %(levelname)-8s ] %(message)s")
    try:
        return backup(Bitwarden(), args.folder, args.prune, args.dry_run)
    except BackupError as e:
        logger.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
