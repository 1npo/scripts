#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_gmail.py. Run from the repo root: uv run tests/python/test_backup_gmail.py

Gmail is faked two ways: an in-memory object that answers the few GmailApi calls the sync
makes, and a small HTTP server on 127.0.0.1 for the token and API endpoints. The gpg round
trip is real (symmetric, so it needs no keyring) and is skipped when gpg isn't installed.
Nothing here touches the network.
"""

import base64
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_gmail.py"
spec = importlib.util.spec_from_file_location("backup_gmail", SCRIPT)
bg = importlib.util.module_from_spec(spec)
sys.modules["backup_gmail"] = bg
spec.loader.exec_module(bg)


def client_file(test: unittest.TestCase, content: str | None = None) -> str:
    """A downloaded OAuth client file, removed after the test."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    path = Path(folder.name) / "client.json"
    path.write_text(content or json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}))
    return str(path)

LABELS = [
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "SENT", "name": "SENT", "type": "system"},
    {"id": "DRAFT", "name": "DRAFT", "type": "system"},
    {"id": "SPAM", "name": "SPAM", "type": "system"},
    {"id": "TRASH", "name": "TRASH", "type": "system"},
    {"id": "STARRED", "name": "STARRED", "type": "system"},
    {"id": "IMPORTANT", "name": "IMPORTANT", "type": "system"},
    {"id": "UNREAD", "name": "UNREAD", "type": "system"},
    {"id": "CATEGORY_PROMOTIONS", "name": "CATEGORY_PROMOTIONS", "type": "system"},
    {"id": "Label_1", "name": "Work", "type": "user"},
    {"id": "Label_2", "name": "Receipts", "type": "user"},
    {"id": "Label_3", "name": "Café", "type": "user"},
    {"id": "Label_4", "name": "Home/Bills", "type": "user"},
]  # fmt: skip


class FakeGmail:
    """Stands in for GmailApi. folders: {label id or None for All Mail: {message id: raw}}"""

    def __init__(self, folders):
        self.folders = folders
        self.body_fetches = 0

    def list_labels(self):
        return LABELS

    def list_ids(self, folder):
        return sorted(self.folders.get(folder.id, {}), key=lambda i: int(i, 16))

    def get_raw(self, message_id):
        self.body_fetches += 1
        for messages in self.folders.values():
            if message_id in messages:
                return messages[message_id], time.gmtime(1704103200)
        return None


def msg(subject: str, body: str = "hello\r\n") -> bytes:
    return f"Subject: {subject}\r\n\r\n{body}".encode()


def make_account():
    return {
        "INBOX": {"64": msg("in 1"), "65": msg("in 2")},
        "SENT": {"c8": msg("sent 1")},
        "Label_1": {"64": msg("in 1"), "12c": msg("work only")},
        None: {
            "64": msg("in 1"),
            "65": msg("in 2"),
            "c8": msg("sent 1"),
            "12c": msg("work only"),
            "190": msg("archived, no label"),
        },
    }


class TestPlanFolders(unittest.TestCase):
    def test_default_order_skips_views_and_spam_trash(self):
        plan = bg.plan_folders(LABELS, False, set())

        self.assertEqual(
            [f.display for f in plan],
            ["INBOX", "Sent Mail", "Café", "Drafts", "Home/Bills", "Receipts", "Work", "All Mail"],
        )

    def test_all_mail_has_no_label_id(self):
        plan = bg.plan_folders(LABELS, False, set())

        self.assertIsNone(plan[-1].id)

    def test_spam_trash_opt_in_adds_them(self):
        names = {f.display for f in bg.plan_folders(LABELS, True, set())}

        self.assertTrue({"Spam", "Trash"} <= names)
        self.assertFalse({"STARRED", "IMPORTANT", "CATEGORY_PROMOTIONS", "UNREAD"} & names)

    def test_exclude_by_name_or_id(self):
        plan = bg.plan_folders(LABELS, False, {"Café", "Label_1"})

        self.assertFalse({"Café", "Work"} & {f.display for f in plan})

    def test_filenames(self):
        plan = {f.display: f.filename for f in bg.plan_folders(LABELS, False, set())}

        self.assertEqual(plan["Sent Mail"], "Sent Mail.mbox")
        self.assertEqual(plan["Café"], "Café.mbox")
        self.assertEqual(plan["Home/Bills"], "Home - Bills.mbox")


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

    def sync(self, api, **kw):
        folders = bg.plan_folders(api.list_labels(), False, set())
        return bg.sync_mailbox(api, folders, self.state, self.mail, **kw)

    def count(self, name):
        return (self.mail / name).read_bytes().count(b"From MAILER-DAEMON ")

    def test_each_message_stored_once_in_first_folder(self):
        stats = self.sync(FakeGmail(make_account()))

        self.assertEqual(stats.new, 5)
        self.assertEqual(self.count("INBOX.mbox"), 2)
        self.assertEqual(self.count("Sent Mail.mbox"), 1)
        self.assertEqual(self.count("Work.mbox"), 1)  # 64 was already in INBOX
        self.assertEqual(self.count("All Mail.mbox"), 1)  # only the unlabeled one
        self.assertIn(b"archived, no label", (self.mail / "All Mail.mbox").read_bytes())
        self.assertTrue(self.state.data["dirty"])

    def test_second_run_downloads_only_new_mail(self):
        account = make_account()
        self.sync(FakeGmail(account))
        self.state = bg.State(self.tmp / "state.json")  # as if a fresh process
        account["INBOX"]["1f4"] = msg("brand new")
        account[None]["1f4"] = msg("brand new")
        api = FakeGmail(account)

        stats = self.sync(api)

        self.assertEqual(stats.new, 1)
        self.assertEqual(api.body_fetches, 1)
        self.assertEqual(self.count("INBOX.mbox"), 3)

    def test_deleted_mail_stays_in_backup(self):
        account = make_account()
        self.sync(FakeGmail(account))
        del account["INBOX"]["64"]

        self.sync(FakeGmail(account))

        self.assertIn(b"Subject: in 1", (self.mail / "INBOX.mbox").read_bytes())

    def test_dry_run_writes_nothing(self):
        stats = self.sync(FakeGmail(make_account()), dry_run=True)

        self.assertEqual(stats.new, 5)
        self.assertFalse(self.mail.exists())
        self.assertFalse((self.tmp / "state.json").exists())
        self.assertFalse(self.state.data["dirty"])

    def test_deleted_between_list_and_fetch_is_skipped(self):
        api = FakeGmail({"INBOX": {"1": msg("a"), "2": msg("b")}})
        orig = api.get_raw
        api.get_raw = lambda message_id: None if message_id == "1" else orig(message_id)

        stats = self.sync(api)

        self.assertEqual(stats.new, 1)
        self.assertEqual(self.count("INBOX.mbox"), 1)

    def test_state_survives_reload(self):
        self.sync(FakeGmail(make_account()))

        reloaded = bg.State(self.tmp / "state.json")

        self.assertEqual(reloaded.seen, {"64", "65", "c8", "12c", "190"})
        self.assertEqual(reloaded.folder("INBOX")["count"], 2)

    def test_failure_keeps_progress_so_far(self):
        api = FakeGmail(make_account())
        orig = api.get_raw

        def flaky(message_id):
            if message_id == "c8":
                raise bg.BackupError("boom")
            return orig(message_id)

        api.get_raw = flaky

        with self.assertRaises(bg.BackupError):
            self.sync(api)

        reloaded = bg.State(self.tmp / "state.json")
        self.assertEqual(reloaded.seen, {"64", "65"})


@unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
class TestRunTwice(unittest.TestCase):
    def test_no_new_mail_makes_no_archive(self):
        tmp = Path(tempfile.mkdtemp())  # short path: gpg-agent's socket name has a length limit
        self.addCleanup(shutil.rmtree, tmp, True)
        share = tmp / "share"
        share.mkdir()
        (tmp / "gnupg").mkdir(mode=0o700)
        config = tmp / "config.toml"
        config.write_text(f"""
[gmail]
credentials = "client.json"
refresh_token = "refresh"
[encryption]
method = "gpg"
passphrase = "correct horse"
[[destinations]]
name = "share"
type = "local"
path = "{share}"
""")
        account = make_account()

        def run():
            argv = ["-c", str(config), "--state-dir", str(tmp / "state"), "run"]
            self.assertEqual(bg.main(argv), 0)
            return sorted(p.name for p in share.iterdir())

        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.addCleanup(os.umask, os.umask(0o022))
        with (
            mock.patch.dict(os.environ, {"GNUPGHOME": str(tmp / "gnupg")}),
            mock.patch.object(bg, "connect", lambda *a: FakeGmail(account)),
        ):
            (first,) = run()
            (share / first).rename(share / "gmail-20200101-000000.tar.gz.gpg")
            self.assertEqual(run(), ["gmail-20200101-000000.tar.gz.gpg"])
            del account["INBOX"]["65"], account[None]["65"]  # deleting mail isn't new mail
            self.assertEqual(run(), ["gmail-20200101-000000.tar.gz.gpg"])
            account[None]["1f4"] = msg("brand new")
            self.assertEqual(len(run()), 2)


class TestStateUpgrade(unittest.TestCase):
    def test_imap_state_keeps_mail_recognised(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        old = {
            "folders": {"INBOX": {"uidvalidity": 1, "last_uid": 9, "count": 3},
                        "[Gmail]/Sent Mail": {"uidvalidity": 1, "last_uid": 4, "count": 1}},
            "seen": ["100", "200"],
            "dirty": True,
        }  # fmt: skip
        (tmp / "state.json").write_text(json.dumps(old))

        state = bg.State(tmp / "state.json")

        self.assertEqual(state.seen, {"64", "c8"})  # 100 and 200 in hex
        self.assertEqual(state.folder("Sent Mail"), {"count": 1})
        self.assertEqual(state.folder("INBOX"), {"count": 3})
        self.assertTrue(state.data["dirty"])

    def test_upgraded_state_is_not_converted_twice(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        bg.State(tmp / "state.json").save()
        first = bg.State(tmp / "state.json")
        first.seen.add("64")
        first.save()

        self.assertEqual(bg.State(tmp / "state.json").seen, {"64"})


class FakeGoogle:
    """A local stand-in for Google's token endpoint and the Gmail API."""

    def __init__(self, pages):
        outer = self
        self.pages = pages  # list-messages pages, each a list of ids
        self.messages = {}  # id -> raw bytes
        self.token_posts = []
        self.requests = []
        self.errors = []  # queued (status, body) answers for the next GETs
        self.token_reply = (200, {"access_token": "access"})

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                outer.token_posts.append(dict(urllib.parse.parse_qsl(body)))
                self.reply(*outer.token_reply)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                query = dict(urllib.parse.parse_qsl(url.query))
                outer.requests.append((url.path, query))
                if outer.errors:
                    return self.reply(*outer.errors.pop(0))
                if self.headers["Authorization"] != "Bearer access":
                    return self.reply(401, {"error": {"message": "bad token"}})
                if url.path.endswith("/labels"):
                    return self.reply(200, {"labels": LABELS})
                if url.path.endswith("/messages"):
                    n = int(query.get("pageToken", 0))
                    page = {"messages": [{"id": i} for i in outer.pages[n]]}
                    if n + 1 < len(outer.pages):
                        page["nextPageToken"] = str(n + 1)
                    return self.reply(200, page)
                raw = outer.messages.get(url.path.rsplit("/", 1)[1])
                if raw is None:
                    return self.reply(404, {"error": {"message": "Requested entity was not found."}})
                encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")
                self.reply(200, {"raw": encoded, "internalDate": "1704103200000"})

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class GoogleTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.google = FakeGoogle([["64", "65"], ["c8"]])
        self.addCleanup(self.google.close)
        self.patch(bg, "API_URL", self.google.url)
        self.patch(bg, "TOKEN_URL", self.google.url + "/token")
        self.patch(bg.time, "sleep", lambda s: None)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)


class TestGmailApi(GoogleTestCase):
    def test_list_ids_follows_pages_and_sorts_oldest_first(self):
        self.google.pages = [["c8", "65"], ["64"]]

        ids = bg.GmailApi("access").list_ids(bg.Folder("INBOX", "INBOX", 0))

        self.assertEqual(ids, ["64", "65", "c8"])
        self.assertEqual(self.google.requests[0][1]["labelIds"], "INBOX")
        self.assertEqual(self.google.requests[0][1]["includeSpamTrash"], "false")

    def test_all_mail_lists_without_a_label(self):
        bg.GmailApi("access").list_ids(bg.Folder(None, "All Mail", 3))

        self.assertNotIn("labelIds", self.google.requests[0][1])

    def test_spam_folder_asks_for_spam_and_trash(self):
        bg.GmailApi("access").list_ids(bg.Folder("SPAM", "Spam", 2))

        self.assertEqual(self.google.requests[0][1]["includeSpamTrash"], "true")

    def test_get_raw_decodes_message_and_received_time(self):
        self.google.messages["64"] = b"Subject: hi\r\n\r\nbody\xff"

        raw, received = bg.GmailApi("access").get_raw("64")

        self.assertEqual(raw, b"Subject: hi\r\n\r\nbody\xff")
        self.assertEqual(received.tm_year, 2024)

    def test_get_raw_returns_none_for_deleted_message(self):
        self.assertIsNone(bg.GmailApi("access").get_raw("nope"))

    def test_retries_rate_limit_then_succeeds(self):
        self.google.errors = [(429, {"error": {"message": "slow down"}})] * 2

        labels = bg.GmailApi("access").list_labels()

        self.assertEqual(len(labels), len(LABELS))
        self.assertEqual(len(self.google.requests), 3)

    def fake_clock(self):
        """Make sleeping advance time.monotonic, and return the list of sleeps."""
        now, sleeps = [1000.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        self.patch(bg.time, "monotonic", lambda: now[0])
        self.patch(bg.time, "sleep", sleep)
        return sleeps

    def test_paces_requests_by_their_quota_cost(self):
        sleeps = self.fake_clock()
        self.google.messages["64"] = b"x"
        api = bg.GmailApi("access")

        for _ in range(3):
            api.get_raw("64")

        per_message = bg.MESSAGE_UNITS * 60 / bg.QUOTA_UNITS_PER_MINUTE
        self.assertEqual(len(sleeps), 2)
        for seconds in sleeps:
            self.assertAlmostEqual(seconds, per_message)

    def test_rate_limit_backs_off_for_longer_each_time(self):
        sleeps = self.fake_clock()
        limit = {"error": {"message": "quota", "errors": [{"reason": "rateLimitExceeded"}]}}
        self.google.errors = [(403, limit)] * 4

        bg.GmailApi("access").list_labels()

        self.assertEqual(sleeps, [15, 30, 60, 64])

    def test_gives_up_on_a_lasting_rate_limit(self):
        self.google.errors = [(429, {"error": {"message": "quota"}})] * bg.RATE_LIMIT_ATTEMPTS

        with self.assertRaisesRegex(bg.BackupError, "failed 8 times"):
            bg.GmailApi("access").list_labels()

    def test_expired_token_is_replaced(self):
        api = bg.GmailApi("expired", lambda: "access")

        self.assertEqual(len(api.list_labels()), len(LABELS))
        self.assertEqual(len(self.google.requests), 2)

    def test_token_rejected_after_refresh_fails(self):
        with self.assertRaisesRegex(bg.BackupError, "bad token"):
            bg.GmailApi("expired", lambda: "also expired").list_labels()

        self.assertEqual(len(self.google.requests), 2)

    def test_gives_up_after_repeated_server_errors(self):
        self.google.errors = [(503, {"error": {"message": "down"}})] * bg.HTTP_ATTEMPTS

        with self.assertRaisesRegex(bg.BackupError, "failed 6 times"):
            bg.GmailApi("access").list_labels()

    def test_permission_error_is_not_retried(self):
        self.google.errors = [(403, {"error": {"message": "Gmail API has not been used"}})]

        with self.assertRaisesRegex(bg.BackupError, "not been used"):
            bg.GmailApi("access").list_labels()

        self.assertEqual(len(self.google.requests), 1)


class TestAuth(GoogleTestCase):
    def sign_in(self, refresh_token, **redirect):
        """Run `auth`, playing the browser. Returns (exit code, auth URL query, stdout)."""
        config = self.tmp / "config.toml"
        config.write_text(
            f'[gmail]\ncredentials = "{client_file(self)}"\nrefresh_token = "{refresh_token}"\n'
            + '[encryption]\nmethod = "age"\nrecipients = ["age1x"]\n'
            + '[[destinations]]\nname = "d"\ntype = "local"\npath = "/x"\n'
        )  # fmt: skip
        seen = {}

        def browser(url):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            seen.update(query)

            def hit(**params):
                with contextlib.suppress(urllib.error.HTTPError):
                    target = f"{query['redirect_uri']}/?{urllib.parse.urlencode(params)}"
                    urllib.request.urlopen(target, timeout=5).read()

            def visit():
                hit(state="forged", code="evil")
                hit(state=query["state"], **(redirect or {"code": "good"}))

            thread = threading.Thread(target=visit)
            thread.start()
            self.addCleanup(thread.join)

        self.patch(bg.webbrowser, "open", browser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = bg.main(["-c", str(config), "auth"])
        return code, seen, out.getvalue()

    def test_saves_token_to_pass_and_asks_only_for_read_only_access(self):
        calls = []

        def fake(args, **kwargs):
            calls.append((args, kwargs["input"]))
            return bg.subprocess.CompletedProcess(args, 0, "", "")

        # Faked below run_cmd, so that its signature is tested too.
        self.patch(bg.subprocess, "run", fake)
        self.google.token_reply = (200, {"access_token": "access", "refresh_token": "refresh"})

        code, query, out = self.sign_in("pass:gmail/token")

        self.assertEqual(code, 0)
        self.assertEqual(
            calls, [(["pass", "insert", "--multiline", "--force", "gmail/token"], "refresh\n")]
        )
        self.assertNotIn("refresh\n", out)
        self.assertEqual(query["scope"], "https://www.googleapis.com/auth/gmail.readonly")
        post = self.google.token_posts[0]
        self.assertEqual(post["code"], "good")  # not the forged redirect's "evil"
        digest = hashlib.sha256(post["code_verifier"].encode()).digest()
        self.assertEqual(query["code_challenge"], base64.urlsafe_b64encode(digest).decode().rstrip("="))

    def test_prints_token_when_config_has_no_pass_entry(self):
        self.google.token_reply = (200, {"access_token": "access", "refresh_token": "refresh"})

        code, _, out = self.sign_in("")

        self.assertEqual(code, 0)
        self.assertIn('refresh_token = "refresh"', out)

    def test_refused_sign_in_exits_1_without_asking_for_a_token(self):
        code = self.sign_in("", error="access_denied")[0]

        self.assertEqual(code, 1)
        self.assertEqual(self.google.token_posts, [])

    def test_expired_sign_in_says_what_to_do(self):
        self.google.token_reply = (400, {"error": "invalid_grant"})

        with self.assertRaisesRegex(bg.BackupError, "backup_gmail.py auth"):
            bg.post_token({})


def config_for(**over):
    raw = dict(
        credentials="client.json", refresh_token="rt", include_spam_trash=False,
        exclude=set(),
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

    def test_example_config_has_no_password(self):
        config = bg.load_config(self.write(bg.EXAMPLE_CONFIG))
        self.assertEqual(config.refresh_token, "pass:backup-gmail/refresh-token")
        self.assertNotIn("password", bg.EXAMPLE_CONFIG.replace("passphrase", ""))

    def test_old_app_password_config_is_rejected_with_missing_key(self):
        text = bg.EXAMPLE_CONFIG.replace('credentials = "pass:gcp/backup-scripts.json"', 'user = "a@b.c"')
        with self.assertRaisesRegex(bg.BackupError, "credentials"):
            bg.load_config(self.write(text))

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


class TestReadClient(unittest.TestCase):
    def test_downloaded_file_returns_id_and_secret(self):
        path = client_file(self)

        client = bg.read_client(path, bg.Secrets())

        self.assertEqual(client, ("cid", "sec"))

    def test_pass_entry_is_read_whole(self):
        entry = json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}, indent=2)
        done = subprocess.CompletedProcess([], 0, stdout=entry + "\n", stderr="")

        with mock.patch.object(bg, "run_cmd", return_value=done) as run_cmd:
            client = bg.read_client("pass:gcp/client.json", bg.Secrets())

        self.assertEqual(client, ("cid", "sec"))
        self.assertEqual(run_cmd.call_args.args[0], ["pass", "show", "gcp/client.json"])

    def test_missing_file_raises_backup_error(self):
        with self.assertRaisesRegex(bg.BackupError, "Can't read"):
            bg.read_client("/nonexistent/client.json", bg.Secrets())

    def test_invalid_json_raises_backup_error(self):
        path = client_file(self, "not json")

        with self.assertRaisesRegex(bg.BackupError, "Desktop app"):
            bg.read_client(path, bg.Secrets())

    def test_web_client_raises_backup_error(self):
        path = client_file(self, json.dumps({"web": {"client_id": "cid", "client_secret": "sec"}}))

        with self.assertRaisesRegex(bg.BackupError, "Desktop app"):
            bg.read_client(path, bg.Secrets())


if __name__ == "__main__":
    unittest.main()
