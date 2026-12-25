#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_gcal.py. Run from the repo root: uv run tests/python/test_backup_gcal.py

Google is faked with a small HTTP server on 127.0.0.1 that answers the token and calendar
endpoints. The gpg round trip is real (symmetric, so it needs no keyring) and is skipped
when gpg isn't installed. Nothing here touches the network.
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
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_gcal.py"
spec = importlib.util.spec_from_file_location("backup_gcal", SCRIPT)
bg = importlib.util.module_from_spec(spec)
sys.modules["backup_gcal"] = bg
spec.loader.exec_module(bg)


def client_file(test: unittest.TestCase, content: str | None = None) -> str:
    """A downloaded OAuth client file, removed after the test."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    path = Path(folder.name) / "client.json"
    path.write_text(content or json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}))
    return str(path)

NY = "America/New_York"


def timed(id, start, end, zone=NY, **over):
    return {
        "id": id, "iCalUID": f"{id}@google.com", "status": "confirmed", "etag": '"1"',
        "updated": "2025-01-01T00:00:00.000Z", "summary": id,
        "start": {"dateTime": start, "timeZone": zone},
        "end": {"dateTime": end, "timeZone": zone},
        **over,
    }  # fmt: skip


def make_account():
    """{calendar id: (calendar list entry, events)}"""
    weekly = timed(
        "weekly", "2025-03-03T09:00:00-05:00", "2025-03-03T10:00:00-05:00",
        recurrence=["RRULE:FREQ=WEEKLY;COUNT=4"],
    )  # fmt: skip
    moved = timed(
        "weekly_1", "2025-03-10T15:00:00-04:00", "2025-03-10T16:00:00-04:00",
        iCalUID="weekly@google.com", recurringEventId="weekly",
        originalStartTime={"dateTime": "2025-03-10T13:00:00Z", "timeZone": "UTC"},
    )  # fmt: skip
    cancelled = {
        "id": "weekly_2", "status": "cancelled", "recurringEventId": "weekly",
        "originalStartTime": {"dateTime": "2025-03-17T09:00:00-04:00", "timeZone": NY},
    }  # fmt: skip
    holiday = {
        "id": "h1", "iCalUID": "h1@google.com", "status": "confirmed", "summary": "New Year",
        "start": {"date": "2025-01-01"}, "end": {"date": "2025-01-02"},
    }  # fmt: skip
    return {
        "me@x.com": (
            {"id": "me@x.com", "summary": "me@x.com", "primary": True, "accessRole": "owner"},
            [weekly, moved, cancelled],
        ),
        "fam#1@group": (
            {"id": "fam#1@group", "summary": "Family", "accessRole": "writer"},
            [timed("dinner", "2025-06-01T18:00:00-04:00", "2025-06-01T19:00:00-04:00")],
        ),
        "hol@group": (
            {"id": "hol@group", "summary": "Holidays", "summaryOverride": "Days off",
             "accessRole": "reader", "hidden": True},
            [holiday],
        ),
    }  # fmt: skip


class FakeGoogle:
    """HTTP server for the token and calendar endpoints. Pages hold two items."""

    def __init__(self, account):
        self.account = account
        self.errors = {}  # {path suffix: [(status, body), ...]}, served before real answers
        self.requests = []
        self.token_posts = []
        outer = self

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
                for suffix, queue in outer.errors.items():
                    if url.path.endswith(suffix) and queue:
                        return self.reply(*queue.pop(0))
                if self.headers["Authorization"] != "Bearer access":
                    return self.reply(401, {"error": {"message": "bad token"}})
                if url.path.endswith("/calendarList"):
                    items = [e for e, _ in outer.account.values()]
                    if query.get("showHidden") != "true":
                        items = [e for e in items if not e.get("hidden")]
                else:
                    items = outer.account[urllib.parse.unquote(url.path.split("/")[-2])][1]
                start = int(query.get("pageToken", 0))
                page = {"items": items[start : start + 2], "etag": str(len(outer.requests))}
                if start + 2 < len(items):
                    page["nextPageToken"] = str(start + 2)
                self.reply(200, page)

            def log_message(self, *args):
                pass

        self.token_reply = (200, {"access_token": "access"})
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
        self.google = FakeGoogle(make_account())
        self.addCleanup(self.google.close)
        self.patch(bg, "API_URL", self.google.url)
        self.patch(bg, "TOKEN_URL", self.google.url + "/token")
        self.patch(bg.time, "sleep", lambda s: None)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def patch(self, obj, name, value):
        self.addCleanup(setattr, obj, name, getattr(obj, name))
        setattr(obj, name, value)

    def download(self, exclude=frozenset()):
        api = bg.CalendarApi("access")
        return bg.download(api, bg.list_calendars(api, set(exclude)))


class TestDownload(GoogleTestCase):
    def test_gets_every_calendar_and_page(self):
        snap = self.download()
        self.assertEqual(
            [bg.display_name(c["calendar"]) for c in snap.calendars], ["me@x.com", "Days off", "Family"]
        )
        self.assertEqual(snap.event_count, 5)  # me@x.com has two pages

    def test_exclude_by_name_or_id(self):
        snap = self.download({"Days off", "fam#1@group"})
        self.assertEqual([c["calendar"]["id"] for c in snap.calendars], ["me@x.com"])

    def test_excluding_everything_is_an_error(self):
        with self.assertRaises(bg.BackupError):
            self.download({"me@x.com", "Family", "Holidays"})

    def test_inaccessible_calendar_is_reported_and_others_kept(self):
        self.google.errors["hol%40group/events"] = [(404, {"error": {"message": "Not Found"}})]
        snap = self.download()
        self.assertEqual(len(snap.calendars), 2)
        self.assertIn("Not Found", snap.failed["hol@group"])

    def test_rate_limits_and_server_errors_are_retried(self):
        limited = {"error": {"message": "slow", "errors": [{"reason": "rateLimitExceeded"}]}}
        self.google.errors["hol%40group/events"] = [(403, limited), (429, {}), (503, {})]
        self.assertEqual(self.download().failed, {})

    def test_persistent_server_error_stops_the_run(self):
        self.google.errors["hol%40group/events"] = [(500, {})] * bg.HTTP_ATTEMPTS
        with self.assertRaises(bg.BackupError) as caught:
            self.download()
        self.assertNotIsInstance(caught.exception, bg.AccessError)

    def test_digest_ignores_what_google_changes_on_its_own(self):
        entry, events = self.google.account["fam#1@group"]
        events[0]["attendees"] = [{"email": "a@x.com"}, {"email": "b@x.com"}]
        events[0]["conferenceData"] = {"conferenceId": "abc", "signature": "1"}
        before = self.download().digest()
        events[0]["updated"] = "2026-01-01T00:00:00.000Z"
        events[0]["attendees"].reverse()
        events[0]["conferenceData"]["signature"] = "2"
        entry.update(colorId="7", backgroundColor="#000000", selected=True, hidden=True)
        self.assertEqual(self.download().digest(), before)
        events[0]["attendees"].pop()
        self.assertNotEqual(self.download().digest(), before)

    def test_digest_ignores_etags_but_not_changes(self):
        before = self.download().digest()
        events = self.google.account["fam#1@group"][1]
        events[0]["etag"] = '"2"'
        self.assertEqual(self.download().digest(), before)
        events[0]["summary"] = "lunch"
        self.assertNotEqual(self.download().digest(), before)


class TestFiles(unittest.TestCase):
    def test_names_are_safe_and_unique(self):
        names = ["../../etc/x", "Work", "work", "manifest", "", "é" * 300]
        stems = bg.file_stems([{"id": str(i), "summary": n} for i, n in enumerate(names)])
        self.assertEqual(stems["0"], "_.._etc_x")
        self.assertEqual([stems["1"], stems["2"], stems["3"]], ["Work", "work (2)", "manifest (2)"])
        self.assertEqual(stems["4"], "4")  # unnamed: falls back to the id
        self.assertLessEqual(len(stems["5"].encode()), 180)
        self.assertEqual(len(set(stems.values())), len(names))


def unfold(ics):
    return ics.replace("\r\n ", "").split("\r\n")


def vevents(lines):
    text = "\n".join(lines)
    return [e.splitlines() for e in re.findall(r"BEGIN:VEVENT\n(.*?\n)END:VEVENT", text, re.S)]


class TestIcs(unittest.TestCase):
    def convert(self, events, entry=None, info=None):
        return bg.to_ics({"id": "c", "summary": "Cal", **(entry or {})}, info or {}, events)

    def one(self, event, **kw):
        return vevents(unfold(self.convert([event], **kw)))[0]

    def test_recurring_event_with_moved_and_cancelled_instances(self):
        lines = unfold(self.convert(make_account()["me@x.com"][1]))
        master, moved = vevents(lines)  # the cancelled instance is not an event of its own
        self.assertIn(f"DTSTART;TZID={NY}:20250303T090000", master)
        self.assertIn("RRULE:FREQ=WEEKLY;COUNT=4", master)
        self.assertIn(f"EXDATE;TZID={NY}:20250317T090000", master)
        self.assertIn("UID:weekly@google.com", moved)
        # Given in UTC, but written in the recurring event's time zone.
        self.assertIn(f"RECURRENCE-ID;TZID={NY}:20250310T090000", moved)
        self.assertIn(f"DTSTART;TZID={NY}:20250310T150000", moved)

    def test_timezone_definition(self):
        lines = unfold(self.convert(make_account()["me@x.com"][1]))
        self.assertEqual(lines.count("BEGIN:VTIMEZONE"), 1)
        i = lines.index("DTSTART:20250309T020000")  # US clocks go forward, 2025
        self.assertEqual(
            lines[i - 1 : i + 5],
            ["BEGIN:DAYLIGHT", "DTSTART:20250309T020000", "TZOFFSETFROM:-0500",
             "TZOFFSETTO:-0400", "TZNAME:EDT", "END:DAYLIGHT"],
        )  # fmt: skip
        self.assertIn("DTSTART:20251102T020000", lines)  # and back

    def test_all_day(self):
        event = self.one(make_account()["hol@group"][1][0])
        self.assertIn("DTSTART;VALUE=DATE:20250101", event)
        self.assertIn("DTEND;VALUE=DATE:20250102", event)

    def test_utc_and_unknown_zones_are_written_in_utc(self):
        for zone in ("UTC", "Not/AZone", None):
            event = self.one(timed("a", "2025-01-01T10:00:00+02:00", "2025-01-01T11:00:00+02:00", zone))
            self.assertIn("DTSTART:20250101T080000Z", event)

    def test_text_cannot_inject_lines(self):
        event = self.one(
            timed("a", "2025-01-01T10:00:00Z", "2025-01-01T11:00:00Z",
                  summary="a;b,c\\d\r\nEND:VEVENT", attendees=[{"email": "x@y", "displayName": 'Q"\n'}])
        )  # fmt: skip
        self.assertIn(r"SUMMARY:a\;b\,c\\d\nEND:VEVENT", event)
        self.assertIn('ATTENDEE;CN="Q\' ";ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION:mailto:x@y', event)

    def test_lines_fold_at_75_bytes(self):
        text = "日本語" * 60
        ics = self.convert([timed("a", "2025-01-01T10:00:00Z", "2025-01-01T11:00:00Z", summary=text)])
        self.assertLessEqual(max(len(line) for line in ics.encode().split(b"\r\n")), 75)
        self.assertIn(f"SUMMARY:{text}", unfold(ics))

    def test_reminders(self):
        default = {"defaultReminders": [{"method": "popup", "minutes": 30}]}
        start, end = "2025-01-01T10:00:00Z", "2025-01-01T11:00:00Z"
        event = self.one(timed("a", start, end, reminders={"useDefault": True}), info=default)
        self.assertIn("TRIGGER:-PT30M", event)
        own = {"useDefault": False, "overrides": [{"method": "email", "minutes": 5}]}
        event = self.one(timed("a", start, end, reminders=own), info=default)
        self.assertIn("TRIGGER:-PT5M", event)
        self.assertNotIn("TRIGGER:-PT30M", event)


class TestAuth(GoogleTestCase):
    CONFIG = 'credentials = "{}"\nrefresh_token = "{}"\n'

    def sign_in(self, refresh_token, **redirect):
        """Run `auth`, playing the browser. Returns (exit code, auth URL query, stdout)."""
        config = self.tmp / "config.toml"
        config.write_text(
            "[gcal]\n" + self.CONFIG.format(client_file(self), refresh_token)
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

    def test_saves_token_to_pass_and_ignores_forged_redirect(self):
        calls = []

        def fake(args, timeout=None, check=False, stdin=None):
            calls.append((args, stdin))
            return bg.subprocess.CompletedProcess(args, 0, "", "")

        self.patch(bg, "run_cmd", fake)
        self.google.token_reply = (200, {"access_token": "access", "refresh_token": "refresh"})
        code, query, out = self.sign_in("pass:gcal/token")
        self.assertEqual(code, 0)
        self.assertEqual(
            calls, [(["pass", "insert", "--multiline", "--force", "gcal/token"], "refresh\n")]
        )
        self.assertNotIn("refresh\n", out)
        self.assertTrue(query["scope"].endswith("calendar.readonly"))
        post = self.google.token_posts[0]
        self.assertEqual(post["code"], "good")
        self.assertEqual(post["redirect_uri"], query["redirect_uri"])
        digest = hashlib.sha256(post["code_verifier"].encode()).digest()
        self.assertEqual(query["code_challenge"], base64.urlsafe_b64encode(digest).decode().rstrip("="))

    def test_prints_token_when_config_has_no_pass_entry(self):
        self.google.token_reply = (200, {"access_token": "access", "refresh_token": "refresh"})
        code, _, out = self.sign_in("")
        self.assertEqual(code, 0)
        self.assertIn('refresh_token = "refresh"', out)

    def test_refused(self):
        self.assertEqual(self.sign_in("", error="access_denied")[0], 1)
        self.assertEqual(self.google.token_posts, [])

    def test_expired_sign_in_says_what_to_do(self):
        self.google.token_reply = (400, {"error": "invalid_grant"})
        with self.assertRaisesRegex(bg.BackupError, "backup_gcal.py auth"):
            bg.post_token({})


@unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
class TestEndToEnd(GoogleTestCase):
    def setUp(self):
        super().setUp()
        home = Path(tempfile.mkdtemp())  # short path: gpg-agent's socket name has a length limit
        self.addCleanup(shutil.rmtree, home, True)
        old = os.environ.get("GNUPGHOME")
        os.environ["GNUPGHOME"] = str(home)
        self.addCleanup(
            lambda: os.environ.pop("GNUPGHOME") if old is None else os.environ.update(GNUPGHOME=old)
        )
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        self.share = self.tmp / "share"
        self.share.mkdir()
        self.config = self.tmp / "config.toml"
        self.config.write_text(f"""
[gcal]
credentials = "{client_file(self)}"
refresh_token = "refresh"
[encryption]
method = "gpg"
passphrase = "correct horse"
[[destinations]]
name = "share"
type = "local"
path = "{self.share}"
""")

    def run_script(self, *args):
        return bg.main(["-c", str(self.config), "--state-dir", str(self.tmp / "state"), *args])

    def archives(self):
        return sorted(self.share.iterdir())

    def test_run_then_restore(self):
        self.assertEqual(self.run_script("run"), 0)
        (archive,) = self.archives()
        self.assertNotIn(b"VCALENDAR", archive.read_bytes())
        self.assertEqual(sorted(p.name for p in (self.tmp / "state").rglob("*") if p.is_file()),
                         ["lock", "state.json"])  # fmt: skip
        dec = bg.subprocess.run(
            ["gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
             "--passphrase", "correct horse", "--decrypt", str(archive)],
            capture_output=True,
        )  # fmt: skip
        self.assertEqual(dec.returncode, 0, dec.stderr)
        # A stub `age` that just cats the file stands in for the interactive passphrase.
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "age").write_text('#!/bin/sh\nfor last; do :; done\ncat "$last"\n')
        (bindir / "age").chmod(0o755)
        self.patch(os, "environ", {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"})
        plain = self.tmp / "gcal.tar.gz.age"
        plain.write_bytes(dec.stdout)
        out = self.tmp / "out"
        self.assertEqual(self.run_script("restore", str(plain), str(out)), 0)

        self.assertEqual(
            sorted(p.name for p in out.iterdir()),
            ["Days off.ics", "Days off.json", "Family.ics", "Family.json", "manifest.json",
             "me@x.com.ics", "me@x.com.json"],
        )  # fmt: skip
        saved = json.loads((out / "me@x.com.json").read_text())
        self.assertEqual(saved["events"], sorted(make_account()["me@x.com"][1], key=lambda e: e["id"]))

    def test_second_run_archives_only_changes(self):
        self.run_script("run")
        self.assertEqual(self.run_script("run"), 0)
        self.assertEqual(len(self.archives()), 1)
        for event in self.google.account["hol@group"][1]:
            event["updated"] = "2026-01-01T00:00:00.000Z"
        self.assertEqual(self.run_script("run"), 0)
        self.assertEqual(len(self.archives()), 1)
        first = self.archives()[0]
        first.rename(first.with_name("gcal-20200101-000000.tar.gz.gpg"))  # same-second names clash
        self.google.account["hol@group"][1].clear()
        self.assertEqual(self.run_script("run"), 0)
        self.assertEqual(len(self.archives()), 2)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_script("run", "--dry-run"), 0)
        self.assertEqual(self.archives(), [])
        self.assertFalse((self.tmp / "state").exists())

    def test_failed_upload_is_retried_next_run(self):
        self.share.rmdir()
        self.assertEqual(self.run_script("run"), 1)
        self.share.mkdir()
        self.assertEqual(self.run_script("run"), 0)
        self.assertEqual(len(self.archives()), 1)

    def test_partial_backup_is_uploaded_but_exits_1(self):
        self.google.errors["hol%40group/events"] = [(404, {})]
        self.assertEqual(self.run_script("run"), 1)
        self.assertEqual(len(self.archives()), 1)


def config_for(**over):
    raw = dict(
        credentials="client.json", refresh_token="r", exclude=set(), pass_timeout=1,
        method="age", recipients=["age1abc"], recipients_file=None, passphrase=None, prefix="gcal",
        compress_level=1, keep_last=2, keep_local=False, skip_if_unchanged=True, destinations=[],
    )  # fmt: skip
    raw.update(over)
    return bg.Config(**raw)


class TestUpload(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.archive = self.tmp / "gcal-20260105-030000.tar.gz.age"
        self.archive.write_bytes(b"cipher")
        self.calls = []
        self.addCleanup(setattr, bg, "run_cmd", bg.run_cmd)

        def fake(args, timeout=None, check=False, stdin=None):
            self.calls.append(args)
            listing = "\n".join(f"gcal-202601{d}-030000.tar.gz.age" for d in ("01", "02", "05"))
            return bg.subprocess.CompletedProcess(args, 0, listing if args[1] == "lsf" else "", "")

        bg.run_cmd = fake

    def test_local_prunes_only_our_archives(self):
        share = self.tmp / "share"
        share.mkdir()
        for name in ("gcal-20260101-030000.tar.gz.age", "gcal-20260103-030000.tar.gz.age",
                     "gmail-20260101-030000.tar.gz.age"):  # fmt: skip
            (share / name).write_bytes(b"old")
        bg.upload(bg.Destination("nas", "local", str(share)), self.archive, config_for())
        self.assertEqual(
            sorted(p.name for p in share.iterdir()),
            ["gcal-20260103-030000.tar.gz.age", "gcal-20260105-030000.tar.gz.age",
             "gmail-20260101-030000.tar.gz.age"],
        )  # fmt: skip

    def test_rclone(self):
        bg.upload(bg.Destination("gd", "rclone", "gd:B"), self.archive, config_for())
        self.assertEqual(self.calls[0][3], "gd:B/gcal-20260105-030000.tar.gz.age")
        self.assertEqual(self.calls[-1], ["rclone", "deletefile", "gd:B/gcal-20260101-030000.tar.gz.age"])

    def test_rsync(self):
        bg.upload(bg.Destination("box", "rsync", "u@h:/b"), self.archive, config_for())
        self.assertEqual((self.calls[0][0], self.calls[0][-1]), ("rsync", "u@h:/b/"))


class TestConfig(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text(text)
            return bg.load_config(path)

    def test_example_config_loads(self):
        config = self.load(bg.EXAMPLE_CONFIG)
        self.assertEqual([d.type for d in config.destinations], ["local", "rclone"])
        self.assertEqual((config.prefix, config.keep_last), ("gcal", 30))

    def test_missing_key(self):
        with self.assertRaisesRegex(bg.BackupError, "credentials"):
            self.load(bg.EXAMPLE_CONFIG.replace("credentials =", "client ="))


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
