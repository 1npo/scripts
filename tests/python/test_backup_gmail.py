#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_gmail.py. Run from the repo root: uv run tests/python/test_backup_gmail.py

Gmail is faked with an in-memory object that answers the few imaplib calls the script
makes. The gpg round trip is real (symmetric, so it needs no keyring) and is skipped
when gpg isn't installed. Nothing here touches the network.
"""

import importlib.util
import io
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_gmail.py"
spec = importlib.util.spec_from_file_location("backup_gmail", SCRIPT)
bg = importlib.util.module_from_spec(spec)
sys.modules["backup_gmail"] = bg
spec.loader.exec_module(bg)

LIST_LINES = [
    b'(\\HasNoChildren) "/" "INBOX"',
    b'(\\HasNoChildren) "/" "Work"',
    b'(\\HasNoChildren) "/" "Receipts"',
    b'(\\HasNoChildren) "/" "Caf&AOk-"',
    b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
    b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
    b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"',
    b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"',
    b'(\\HasNoChildren \\Flagged) "/" "[Gmail]/Starred"',
    b'(\\HasNoChildren \\Important) "/" "[Gmail]/Important"',
    b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
]


class FakeImap:
    """folders: {name: {uid: (gm_msgid, raw bytes)}}"""

    def __init__(self, folders, validity=1):
        self.folders = folders
        self.validity = validity
        self.selected = None
        self.body_fetches = 0

    def list(self):
        return "OK", LIST_LINES

    def select(self, mailbox, readonly=False):
        name = mailbox.strip('"')
        if name not in self.folders:
            return "NO", [b"nope"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def response(self, code):
        return code, [str(self.validity).encode()]

    def uid(self, command, *args):
        msgs = self.folders[self.selected]
        if command == "SEARCH":
            first = int(args[1].split()[1].split(":")[0])
            return "OK", [" ".join(str(u) for u in sorted(msgs) if u >= first).encode()]
        uids = [int(u) for u in args[0].split(",")]
        if "BODY.PEEK[]" in args[1]:
            self.body_fetches += 1
            uid = uids[0]
            if uid not in msgs:
                return "OK", [None]
            head = f'1 (UID {uid} INTERNALDATE "01-Jan-2024 10:00:00 +0000" BODY[] {{9}}'.encode()
            return "OK", [(head, msgs[uid][1]), b")"]
        return "OK", [f"1 (UID {u} X-GM-MSGID {msgs[u][0]})".encode() for u in uids if u in msgs]


def msg(subject: str, body: str = "hello\r\n") -> bytes:
    return f"Subject: {subject}\r\n\r\n{body}".encode()


def make_account():
    return {
        "INBOX": {1: ("100", msg("in 1")), 2: ("101", msg("in 2"))},
        "[Gmail]/Sent Mail": {1: ("200", msg("sent 1"))},
        "Work": {1: ("100", msg("in 1")), 2: ("300", msg("work only"))},
        "Receipts": {},
        "Caf&AOk-": {},
        "[Gmail]/All Mail": {
            1: ("100", msg("in 1")),
            2: ("101", msg("in 2")),
            3: ("200", msg("sent 1")),
            4: ("300", msg("work only")),
            5: ("400", msg("archived, no label")),
        },
    }


class TestFolders(unittest.TestCase):
    def test_plan_order_and_skips(self):
        plan = bg.plan_folders(LIST_LINES, False, set())
        self.assertEqual(
            [f.display for f in plan],
            ["INBOX", "[Gmail]/Sent Mail", "Café", "Receipts", "Work", "[Gmail]/All Mail"],
        )

    def test_spam_trash_opt_in(self):
        plan = bg.plan_folders(LIST_LINES, True, set())
        names = {f.display for f in plan}
        self.assertTrue({"[Gmail]/Trash", "[Gmail]/Spam"} <= names)
        self.assertNotIn("[Gmail]/Starred", names)

    def test_exclude_by_decoded_name(self):
        plan = bg.plan_folders(LIST_LINES, False, {"Café", "Work"})
        self.assertFalse({"Café", "Work"} & {f.display for f in plan})

    def test_filenames(self):
        plan = {f.display: f.filename for f in bg.plan_folders(LIST_LINES, False, set())}
        self.assertEqual(plan["[Gmail]/Sent Mail"], "Sent Mail.mbox")
        self.assertEqual(plan["Café"], "Café.mbox")

    def test_utf7(self):
        self.assertEqual(bg.decode_utf7("Caf&AOk-"), "Café")
        self.assertEqual(bg.decode_utf7("R&-D"), "R&D")
        self.assertEqual(bg.decode_utf7("&ZeVnLIqe-"), "日本語")

    def test_quote_mailbox(self):
        self.assertEqual(bg.quote_mailbox('a"b\\c'), '"a\\"b\\\\c"')


class TestMbox(unittest.TestCase):
    def test_from_lines_are_escaped_and_crlf_normalised(self):
        out = bg.mbox_entry(b"Subject: x\r\n\r\nFrom me\r\n>From you\r\n", None)
        lines = out.split(b"\n")
        self.assertTrue(lines[0].startswith(b"From MAILER-DAEMON "))
        self.assertIn(b">From me", lines)
        self.assertIn(b">>From you", lines)
        self.assertNotIn(b"\r", out)
        self.assertTrue(out.endswith(b"\n\n"))

    def test_adds_missing_final_newline(self):
        self.assertTrue(bg.mbox_entry(b"Subject: x\n\nbody", time.gmtime(0)).endswith(b"body\n\n"))


class TestSync(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mail = self.tmp / "mail"
        self.state = bg.State(self.tmp / "state.json")

    def sync(self, imap, **kw):
        folders = bg.plan_folders(imap.list()[1], False, set())
        return bg.sync_mailbox(imap, folders, self.state, self.mail, **kw)

    def count(self, name):
        return (self.mail / name).read_bytes().count(b"\nFrom MAILER-DAEMON ") + (
            (self.mail / name).read_bytes().startswith(b"From MAILER-DAEMON ")
        )

    def test_each_message_stored_once_in_first_folder(self):
        stats = self.sync(FakeImap(make_account()))
        self.assertEqual(stats.new, 5)
        self.assertEqual(self.count("INBOX.mbox"), 2)
        self.assertEqual(self.count("Sent Mail.mbox"), 1)
        self.assertEqual(self.count("Work.mbox"), 1)  # 100 was already in INBOX
        self.assertEqual(self.count("All Mail.mbox"), 1)  # only the unlabeled one
        self.assertIn(b"archived, no label", (self.mail / "All Mail.mbox").read_bytes())
        self.assertTrue(self.state.data["dirty"])

    def test_second_run_downloads_only_new_mail(self):
        account = make_account()
        self.sync(FakeImap(account))
        self.state = bg.State(self.tmp / "state.json")  # as if a fresh process
        account["INBOX"][3] = ("500", msg("brand new"))
        account["[Gmail]/All Mail"][6] = ("500", msg("brand new"))
        imap = FakeImap(account)
        stats = self.sync(imap)
        self.assertEqual(stats.new, 1)
        self.assertEqual(imap.body_fetches, 1)
        self.assertEqual(self.count("INBOX.mbox"), 3)

    def test_deleted_mail_stays_in_backup(self):
        account = make_account()
        self.sync(FakeImap(account))
        del account["INBOX"][1]
        self.sync(FakeImap(account))
        self.assertIn(b"Subject: in 1", (self.mail / "INBOX.mbox").read_bytes())

    def test_uidvalidity_change_does_not_duplicate(self):
        account = make_account()
        self.sync(FakeImap(account, validity=1))
        stats = self.sync(FakeImap(account, validity=2))
        self.assertEqual(stats.new, 0)
        self.assertEqual(self.count("INBOX.mbox"), 2)

    def test_dry_run_writes_nothing(self):
        stats = self.sync(FakeImap(make_account()), dry_run=True)
        self.assertEqual(stats.new, 5)
        self.assertFalse(self.mail.exists())
        self.assertFalse((self.tmp / "state.json").exists())
        self.assertFalse(self.state.data["dirty"])

    def test_expunged_message_is_skipped(self):
        imap = FakeImap({"INBOX": {1: ("1", msg("a")), 2: ("2", msg("b"))}})
        orig = imap.uid

        def uid(command, *args):
            if command == "FETCH" and "BODY.PEEK[]" in args[1] and args[0] == "1":
                imap.body_fetches += 1
                return "OK", [None]
            return orig(command, *args)

        imap.uid = uid
        stats = self.sync(imap)
        self.assertEqual(stats.new, 1)

    def test_state_survives_reload(self):
        self.sync(FakeImap(make_account()))
        reloaded = bg.State(self.tmp / "state.json")
        self.assertEqual(reloaded.seen, {"100", "101", "200", "300", "400"})
        self.assertEqual(reloaded.folder("INBOX")["last_uid"], 2)


def config_for(**over):
    raw = dict(
        user="u@gmail.com", password="pw", host="h", include_spam_trash=False, exclude=set(),
        pass_timeout=1, method="age", recipients=["age1abc", "age1def"], recipients_file=None,
        passphrase=None, prefix="gmail", compress_level=1, keep_last=2, keep_local=False,
        skip_if_unchanged=True, destinations=[],
    )  # fmt: skip
    raw.update(over)
    return bg.Config(**raw)


class TestEncryption(unittest.TestCase):
    def test_age_command(self):
        cmd = bg.encrypt_command(config_for(), None)
        self.assertEqual(cmd, ["age", "--encrypt", "-r", "age1abc", "-r", "age1def"])

    def test_age_recipients_file(self):
        cmd = bg.encrypt_command(config_for(recipients=[], recipients_file=Path("/r.txt")), None)
        self.assertEqual(cmd[-2:], ["-R", "/r.txt"])

    def test_gpg_recipient_command(self):
        cmd = bg.encrypt_command(config_for(method="gpg", recipients=["me@x"]), None)
        self.assertIn("--encrypt", cmd)
        self.assertEqual(cmd[cmd.index("--recipient") + 1], "me@x")

    def test_gpg_symmetric_never_puts_passphrase_in_args(self):
        cmd = bg.encrypt_command(config_for(method="gpg", recipients=[], passphrase="secret"), 7)
        self.assertNotIn("secret", cmd)
        self.assertEqual(cmd[cmd.index("--passphrase-fd") + 1], "7")

    @unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
    def test_gpg_archive_round_trip(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        home = tmp / "gnupg"
        home.mkdir(mode=0o700)
        import os

        os.environ["GNUPGHOME"] = str(home)
        self.addCleanup(os.environ.pop, "GNUPGHOME", None)
        mail = tmp / "mail"
        mail.mkdir()
        (mail / "INBOX.mbox").write_bytes(bg.mbox_entry(msg("hi"), None))
        config = config_for(method="gpg", recipients=[], passphrase="pass:x")
        secrets = bg.Secrets()
        secrets._cache["x"] = "correct horse"
        out = tmp / f"gmail-20260101-030000.{config.extension}"

        bg.build_archive(config, secrets, mail, out)

        self.assertFalse(out.with_name(out.name + ".part").exists())
        self.assertNotIn(b"Subject: hi", out.read_bytes())
        self.assertNotIn(b"ustar", out.read_bytes())
        dec = bg.subprocess.run(
            ["gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
             "--passphrase", "correct horse", "--decrypt", str(out)],
            capture_output=True,
        )  # fmt: skip
        self.assertEqual(dec.returncode, 0, dec.stderr)
        with tarfile.open(fileobj=io.BytesIO(dec.stdout), mode="r:gz") as tar:
            names = tar.getnames()
        self.assertIn("gmail-20260101-030000/INBOX.mbox", names)
        self.assertIn("gmail-20260101-030000/manifest.json", names)

    def test_restore_unpacks_flat(self):
        """A stub `age` that just cats the file stands in for decryption."""
        import os

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        bindir = tmp / "bin"
        bindir.mkdir()
        stub = bindir / "age"
        stub.write_text('#!/bin/sh\nfor last; do :; done\ncat "$last"\n')
        stub.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)
        src = tmp / "INBOX.mbox"
        src.write_bytes(bg.mbox_entry(msg("hi"), None))
        archive = tmp / "gmail-20260101-030000.tar.gz.age"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(src, arcname="gmail-20260101-030000/INBOX.mbox")

        names = bg.restore_archive(archive, tmp / "out", None)

        self.assertEqual(names, ["INBOX.mbox"])
        self.assertIn(b"Subject: hi", (tmp / "out" / "INBOX.mbox").read_bytes())

    def test_restore_rejects_unknown_extension(self):
        with self.assertRaises(bg.BackupError):
            bg.restore_archive(Path("x.tar.gz"), Path("/nonexistent"), None)


class TestRetention(unittest.TestCase):
    def test_keeps_newest_and_ignores_other_files(self):
        config = config_for()
        names = [
            "gmail-20260101-030000.tar.gz.age",
            "gmail-20260103-030000.tar.gz.age",
            "gmail-20260102-030000.tar.gz.age",
            "notes.txt",
            "gmail-20260105-030000.tar.gz.gpg",  # other method: not ours
            "other-20250101-000000.tar.gz.age",
        ]
        self.assertEqual(bg.old_archives(names, config, 2), ["gmail-20260101-030000.tar.gz.age"])

    def test_zero_means_keep_all(self):
        names = [f"gmail-2026010{i}-030000.tar.gz.age" for i in range(1, 6)]
        self.assertEqual(bg.old_archives(names, config_for(), 0), [])

    def test_rclone_join(self):
        self.assertEqual(bg.rclone_join("gd:dir", "a"), "gd:dir/a")
        self.assertEqual(bg.rclone_join("gd:", "a"), "gd:a")
        self.assertEqual(bg.rclone_join("gd:dir/", "a"), "gd:dir/a")


class TestUpload(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.archive = self.tmp / "gmail-20260105-030000.tar.gz.age"
        self.archive.write_bytes(b"cipher")

    def test_local_copies_and_prunes(self):
        dest_dir = self.tmp / "share"
        dest_dir.mkdir()
        for day in ("01", "02", "03"):
            (dest_dir / f"gmail-202601{day}-030000.tar.gz.age").write_bytes(b"old")
        (dest_dir / "keep-me.txt").write_text("x")
        dest = bg.Destination("nas", "local", str(dest_dir))
        bg.upload(dest, self.archive, config_for(keep_last=2))
        left = sorted(p.name for p in dest_dir.iterdir())
        self.assertEqual(
            left,
            ["gmail-20260103-030000.tar.gz.age", "gmail-20260105-030000.tar.gz.age", "keep-me.txt"],
        )

    def test_local_missing_dir_is_an_error_not_created(self):
        dest = bg.Destination("nas", "local", str(self.tmp / "unmounted"))
        with self.assertRaises(bg.BackupError):
            bg.upload(dest, self.archive, config_for())
        self.assertFalse((self.tmp / "unmounted").exists())

    def test_rclone_commands(self):
        calls = []

        def fake(args, timeout=None, check=False):
            calls.append(args)
            out = "\n".join(
                f"gmail-202601{d}-030000.tar.gz.age" for d in ("01", "02", "05")
            )
            return bg.subprocess.CompletedProcess(args, 0, out if args[1] == "lsf" else "", "")

        orig, bg.run_cmd = bg.run_cmd, fake
        self.addCleanup(setattr, bg, "run_cmd", orig)
        dest = bg.Destination("gd", "rclone", "gd:Backups", ["--fast-list"])
        bg.upload(dest, self.archive, config_for(keep_last=2))
        self.assertEqual(calls[0][:2], ["rclone", "copyto"])
        self.assertEqual(calls[0][3], "gd:Backups/gmail-20260105-030000.tar.gz.age")
        self.assertEqual(calls[-1], ["rclone", "deletefile", "gd:Backups/gmail-20260101-030000.tar.gz.age"])

    def test_rsync_command(self):
        calls = []

        def fake(args, timeout=None, check=False):
            calls.append(args)
            return bg.subprocess.CompletedProcess(args, 0, "", "")

        orig, bg.run_cmd = bg.run_cmd, fake
        self.addCleanup(setattr, bg, "run_cmd", orig)
        bg.upload(bg.Destination("box", "rsync", "u@h:/b", ["-e", "ssh -p 2"]), self.archive, config_for())
        self.assertEqual(calls[0][0], "rsync")
        self.assertEqual(calls[0][-1], "u@h:/b/")
        self.assertIn("-e", calls[0])


class TestConfig(unittest.TestCase):
    def write(self, text):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "config.toml"
        path.write_text(text)
        return path

    def test_example_config_loads(self):
        config = bg.load_config(self.write(bg.EXAMPLE_CONFIG))
        self.assertEqual([d.type for d in config.destinations], ["local", "rclone"])
        self.assertEqual(config.extension, "tar.gz.age")
        self.assertEqual(config.destinations[1].location, "gdrive:Backups/gmail")

    def test_missing_config(self):
        with self.assertRaises(bg.BackupError):
            bg.load_config(Path("/nonexistent/config.toml"))

    def test_rejects_passphrase_with_age(self):
        text = bg.EXAMPLE_CONFIG.replace("# passphrase", "passphrase")
        with self.assertRaisesRegex(bg.BackupError, "passphrase"):
            bg.load_config(self.write(text))

    def test_rejects_unknown_destination_type(self):
        text = bg.EXAMPLE_CONFIG.replace('type = "rclone"', 'type = "ftp"')
        with self.assertRaisesRegex(bg.BackupError, "unknown type"):
            bg.load_config(self.write(text))


class TestSecrets(unittest.TestCase):
    def test_plain_values_pass_through(self):
        self.assertEqual(bg.Secrets().resolve("plain"), "plain")

    def test_pass_value_is_first_line_and_cached(self):
        calls = []

        def fake(args, timeout=None, check=False):
            calls.append(args)
            return bg.subprocess.CompletedProcess(args, 0, "line1\nline2\n", "")

        orig, bg.run_cmd = bg.run_cmd, fake
        self.addCleanup(setattr, bg, "run_cmd", orig)
        secrets = bg.Secrets()
        self.assertEqual(secrets.resolve("pass:a/b"), "line1")
        secrets.resolve("pass:a/b")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
