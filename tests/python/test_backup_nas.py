#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/backup_nas.py. Run from the repo root: uv run tests/python/test_backup_nas.py

restic, pass, ssh, ssh-add and ssh-keygen are faked at the script's run_cmd/stream_cmd seam,
so nothing here touches a real repository, password store or agent.
"""

import argparse
import contextlib
import datetime as dt
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_nas.py"
spec = importlib.util.spec_from_file_location("backup_nas", SCRIPT)
nb = importlib.util.module_from_spec(spec)
sys.modules["backup_nas"] = nb
spec.loader.exec_module(nb)

TB = 10**12
GB = 10**9
FINGERPRINT = "SHA256:fakefingerprint"


def done(args, stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args, returncode, stdout, stderr)


class FakeWorld:
    """Answers every external command the script runs, and records what it was asked."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.pass_entries = {"backup-nas/restic-password": "hunter2", "repo-url": "sftp:alias:restic"}
        self.pass_timeout = False
        self.repo_exists = True
        self.latest: dict | None = {"id": "a" * 64, "time": "2026-12-01T03:00:00Z", "summary": {"total_files_processed": 10}}
        self.size = 2 * TB
        self.agent_keys = FINGERPRINT
        self.backup_summary = {"message_type": "summary", "files_new": 2, "files_changed": 1, "data_added": 5000, "snapshot_id": "b" * 64}
        self.backup_exit = 0
        self.removed_files = 3
        # 2 TiB used of 10 TiB, in the MiB that `df -m` prints.
        self.df_output = "Filesystem 1M-blocks Used Avail Capacity Mounted on\nu1 10485760 2097152 8388608 20% /home\n"
        self.df_exit = 0

    def restic_cmd(self, args):
        rest = args[1:]
        if rest[:1] == ["-o"]:
            rest = rest[2:]
        return rest

    def run_cmd(self, args, env=None, timeout=None, check=False):
        self.calls.append(list(args))
        prog = args[0]
        if prog == "pass":
            if self.pass_timeout:
                raise subprocess.TimeoutExpired(args, timeout)
            entry = args[2]
            if entry not in self.pass_entries:
                return done(args, returncode=1, stderr=f"{entry} is not in the password store.")
            return done(args, self.pass_entries[entry] + "\nextra line\n")
        if prog == "ssh-keygen":
            return done(args, f"256 {FINGERPRINT} nick@globule (ED25519)\n")
        if prog == "ssh-add":
            return done(args, f"256 {self.agent_keys} key (ED25519)\n" if self.agent_keys else "", 0 if self.agent_keys else 1)
        if prog == "ssh":
            return done(args, self.df_output, self.df_exit)
        assert prog == "restic", args
        sub = self.restic_cmd(args)
        match sub[0]:
            case "version":
                return done(args, "restic 0.18.0 compiled with go1.24 on linux/amd64\n")
            case "cat":
                return done(args, "{}") if self.repo_exists else done(args, returncode=10, stderr="no repo")
            case "init":
                return done(args, "created restic repository\n")
            case "snapshots":
                return done(args, json.dumps([self.latest] if self.latest else []))
            case "stats":
                return done(args, json.dumps({"total_size": self.size}))
            case "diff":
                stats = {"message_type": "statistics", "removed": {"files": self.removed_files}}
                return done(args, json.dumps(stats) + "\n")
            case "forget":
                return done(args, "[]")
            case "prune" | "check":
                return done(args)
        raise AssertionError(f"unexpected restic command {sub}")

    def stream_cmd(self, args, env):
        self.calls.append(list(args))
        yield json.dumps({"message_type": "status", "percent_done": 0.5})
        yield json.dumps(self.backup_summary)
        return self.backup_exit

    def restic_subcommands(self):
        return [self.restic_cmd(c)[0] for c in self.calls if c[0] == "restic"]


class FakeMailer:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send(self, subject, body):
        self.sent.append((subject, body))

    def subjects(self):
        return [s for s, _ in self.sent]


def make_config(source: Path, **overrides) -> "nb.Config":
    values = dict(
        source_path=source,
        sentinel=".sentinel",
        max_file_drop_percent=10.0,
        password="pass:backup-nas/restic-password",
        pass_timeout=30.0,
        keep_daily=7,
        keep_weekly=4,
        keep_monthly=6,
        prune_day=1,
        check_day=15,
        check_read_subset="5%",
        warn_bytes=int(4.5 * TB),
        alert_bytes=5 * TB,
        step_bytes=10 * GB,
        email={"enabled": False},
        repos=[nb.Repo("hetzner", "pass:repo-url", None)],
    )
    values.update(overrides)
    return nb.Config(**values)


class WorldTestCase(unittest.TestCase):
    def setUp(self):
        self.world = FakeWorld()
        for name in ("run_cmd", "stream_cmd"):
            patcher = mock.patch.object(nb, name, getattr(self.world, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "media"
        self.source.mkdir()
        (self.source / ".sentinel").touch()
        for i in range(9):
            (self.source / f"file{i}").touch()  # 10 files including the sentinel
        patcher = mock.patch.object(nb.os.path, "ismount", lambda p: Path(p) == self.source)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = nb.State(Path(self.tmp.name) / "state" / "state.json")
        self.mailer = FakeMailer()

    def run_backup(self, config=None, today=dt.date(2026, 12, 2), **flags):
        config = config or make_config(self.source)
        args = argparse.Namespace(dry_run=flags.get("dry_run", False), allow_mass_delete=flags.get("allow_mass_delete", False))
        secrets = nb.Secrets(config.pass_timeout)
        return nb.cmd_run(config, self.state, secrets, self.mailer, args, today=today)


class SecretsTest(WorldTestCase):
    def test_resolves_first_line_of_pass_entry(self):
        secrets = nb.Secrets(30)
        self.assertEqual(secrets.resolve("pass:backup-nas/restic-password"), "hunter2")

    def test_plain_values_pass_through(self):
        secrets = nb.Secrets(30)
        self.assertEqual(secrets.resolve("127.0.0.1"), "127.0.0.1")
        self.assertEqual(secrets.resolve(1025), 1025)
        self.assertEqual(self.world.calls, [])

    def test_each_entry_is_read_once(self):
        secrets = nb.Secrets(30)
        secrets.resolve("pass:repo-url")
        secrets.resolve("pass:repo-url")
        self.assertEqual(len(self.world.calls), 1)

    def test_timeout_aborts(self):
        self.world.pass_timeout = True
        with self.assertRaisesRegex(nb.AbortRun, "gpg-agent"):
            nb.Secrets(30).resolve("pass:repo-url")

    def test_missing_entry_aborts(self):
        with self.assertRaisesRegex(nb.AbortRun, "not in the password store"):
            nb.Secrets(30).resolve("pass:nope")


class ConfigTest(unittest.TestCase):
    def write(self, text):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
        tmp.write(text)
        tmp.close()
        self.addCleanup(Path(tmp.name).unlink)
        return Path(tmp.name)

    def test_example_config_loads(self):
        config = nb.load_config(self.write(nb.EXAMPLE_CONFIG))
        self.assertEqual([r.name for r in config.repos], ["hetzner"])
        self.assertEqual(config.alert_bytes, 5 * TB)
        self.assertEqual(config.step_bytes, 10 * GB)
        self.assertEqual(config.repos[0].ssh_key, Path("~/.ssh/id_hetzner_backup").expanduser())

    def test_missing_key_is_reported(self):
        with self.assertRaisesRegex(nb.BackupError, "'source'"):
            nb.load_config(self.write('[restic]\npassword = "x"\n[[repos]]\nname = "a"\nrepository = "b"\n'))

    def test_duplicate_repo_names_rejected(self):
        text = nb.EXAMPLE_CONFIG + '\n[[repos]]\nname = "hetzner"\nrepository = "x"\n'
        with self.assertRaisesRegex(nb.BackupError, "duplicate"):
            nb.load_config(self.write(text))


class ScheduleTest(unittest.TestCase):
    def test_monthly_due(self):
        due = nb.monthly_due
        self.assertTrue(due(None, 1, dt.date(2026, 12, 1)))
        self.assertFalse(due("2026-12-01", 1, dt.date(2026, 12, 20)))
        self.assertTrue(due("2026-11-01", 1, dt.date(2026, 12, 3)))  # missed the 1st, catches up
        self.assertFalse(due("2026-11-15", 15, dt.date(2026, 12, 14)))
        self.assertTrue(due("2026-11-15", 15, dt.date(2026, 12, 15)))


class SizeAlertTest(unittest.TestCase):
    def test_alert_sequence(self):
        config = make_config(Path("/x"))
        state: dict = {}
        sizes_and_counts = [
            (4 * TB, 0),
            (int(4.6 * TB), 1),  # warning
            (int(4.7 * TB), 0),
            (5 * TB, 1),  # alert
            (5 * TB + 5 * GB, 0),
            (5 * TB + 10 * GB, 1),  # first 10 GB step
            (5 * TB + 35 * GB, 1),  # jumps two steps, alerts once
            (5 * TB + 39 * GB, 0),
            (4 * TB, 0),  # back under: resets
            (int(4.6 * TB), 1),
        ]
        for size, expected in sizes_and_counts:
            with self.subTest(size=size):
                self.assertEqual(len(nb.size_alerts(size, state, config)), expected)


class PreflightTest(WorldTestCase):
    def test_file_drop(self):
        self.assertIsNone(nb.check_file_drop(95, 100, 10))
        self.assertIsNone(nb.check_file_drop(100, None, 10))
        self.assertIn("20.0% fewer", nb.check_file_drop(80, 100, 10))

    def test_missing_sentinel(self):
        (self.source / ".sentinel").unlink()
        with self.assertRaisesRegex(nb.AbortRun, "Sentinel"):
            nb.check_source(make_config(self.source))

    def test_not_a_mount_point(self):
        sub = self.source / "sub"
        sub.mkdir()
        (sub / ".sentinel").touch()
        with self.assertRaisesRegex(nb.AbortRun, "not a mount point"):
            nb.check_source(make_config(sub))

    def test_old_restic_rejected(self):
        with mock.patch.object(nb, "restic_version", return_value=(0, 16, 4)):
            with self.assertRaisesRegex(nb.AbortRun, "0.17.0"):
                nb.check_versions()


class RunTest(WorldTestCase):
    def test_changed_backup_sends_summary(self):
        self.assertEqual(self.run_backup(), 0)
        self.assertIn("backup", self.world.restic_subcommands())
        self.assertEqual(self.mailer.subjects(), ["Daily summary"])
        body = self.mailer.sent[0][1]
        self.assertIn("removed files 3", body)
        self.assertIn("new files 2, changed 1", body)

    def test_sftp_repos_never_prompt(self):
        self.run_backup()
        backup = next(c for c in self.world.calls if "backup" in c)
        self.assertEqual(backup[1:3], ["-o", "sftp.args=-oBatchMode=yes"])

    def test_unchanged_backup_sends_nothing(self):
        del self.world.backup_summary["snapshot_id"]
        self.world.backup_summary.update(files_new=0, files_changed=0, data_added=0)
        self.state.repo("hetzner")["last_prune"] = "2026-12-01"
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(self.mailer.sent, [])
        self.assertNotIn("diff", self.world.restic_subcommands())

    def test_prune_and_check_when_due(self):
        self.run_backup(today=dt.date(2026, 12, 15))
        subs = self.world.restic_subcommands()
        self.assertIn("prune", subs)
        self.assertIn("check", subs)
        self.assertEqual(self.state.repo("hetzner")["last_check"], "2026-12-15")
        self.world.calls.clear()
        self.run_backup(today=dt.date(2026, 12, 16))
        self.assertNotIn("prune", self.world.restic_subcommands())
        self.assertNotIn("check", self.world.restic_subcommands())

    def test_mass_deletion_aborts_before_backup(self):
        self.world.latest["summary"]["total_files_processed"] = 100
        self.assertEqual(self.run_backup(), 1)
        self.assertNotIn("backup", self.world.restic_subcommands())
        self.assertNotIn("forget", self.world.restic_subcommands())
        self.assertEqual(self.mailer.subjects(), ["Backup aborted"])
        self.assertIn("--allow-mass-delete", self.mailer.sent[0][1])

    def test_allow_mass_delete_backs_up(self):
        self.world.latest["summary"]["total_files_processed"] = 100
        self.assertEqual(self.run_backup(allow_mass_delete=True), 0)
        self.assertIn("backup", self.world.restic_subcommands())

    def test_unmounted_source_aborts_without_touching_repos(self):
        (self.source / ".sentinel").unlink()
        self.assertEqual(self.run_backup(), 1)
        self.assertEqual(self.world.restic_subcommands(), ["version"])
        self.assertEqual(self.mailer.subjects(), ["Backup aborted"])

    def test_unloaded_ssh_key_skips_repo(self):
        self.world.agent_keys = ""
        config = make_config(self.source, repos=[nb.Repo("hetzner", "pass:repo-url", Path(self.tmp.name) / "key")])
        (Path(self.tmp.name) / "key.pub").touch()
        self.assertEqual(self.run_backup(config), 1)
        self.assertNotIn("backup", self.world.restic_subcommands())
        self.assertEqual(self.mailer.subjects(), ["Repository skipped"])
        self.assertIn("ssh-add", self.mailer.sent[0][1])

    def test_size_alert_email(self):
        self.world.size = 5 * TB
        self.run_backup()
        self.assertEqual(self.mailer.subjects(), ["Size alert"])

    def test_failed_backup_emails(self):
        self.world.backup_exit = 1
        self.assertEqual(self.run_backup(), 1)
        self.assertEqual(self.mailer.subjects()[-1], "Backup failed")

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.run_backup(dry_run=True), 0)
        backup = next(c for c in self.world.calls if "backup" in c)
        self.assertIn("--dry-run", backup)
        self.assertNotIn("forget", self.world.restic_subcommands())
        self.assertEqual(self.mailer.sent, [])
        self.assertFalse(self.state.path.exists())


class InitTest(WorldTestCase):
    def test_init_skips_existing_repo(self):
        self.assertEqual(nb.cmd_init(make_config(self.source), nb.Secrets(30)), 0)
        self.assertNotIn("init", self.world.restic_subcommands())

    def test_init_creates_missing_repo(self):
        self.world.repo_exists = False
        self.assertEqual(nb.cmd_init(make_config(self.source), nb.Secrets(30)), 0)
        self.assertIn("init", self.world.restic_subcommands())


class StatusTest(WorldTestCase):
    def status(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(nb.cmd_status(make_config(self.source), self.state, nb.Secrets(30)), 0)
        return out.getvalue()

    def test_shows_disk_usage_from_server(self):
        out = self.status()
        self.assertIn("disk 2.20 TB of 11.00 TB used (20%)", out)
        self.assertIn(["ssh", "-o", "BatchMode=yes", "alias", "df", "-m"], self.world.calls)

    def test_df_failure_still_reports_repository(self):
        self.world.df_exit = 1
        out = self.status()
        self.assertIn("repository size 2.00 TB, disk unavailable", out)

    def test_non_sftp_repository_runs_no_ssh(self):
        self.world.pass_entries["repo-url"] = "/srv/restic"
        self.assertIn("disk unavailable", self.status())
        self.assertNotIn("ssh", [c[0] for c in self.world.calls])


if __name__ == "__main__":
    unittest.main()
