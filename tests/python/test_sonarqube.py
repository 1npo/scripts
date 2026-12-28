#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for scripts/sonarqube.sh. Run from the repo root: uv run tests/python/test_sonarqube.py

sudo, docker, apt-get, systemctl, curl and sha256sum are faked on PATH, so nothing here
installs anything or talks to Docker or the network.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sonarqube.sh"

FAKES = {
    "id": "echo 1000",
    "sudo": 'exec "$@"',
    "systemctl": "",
    "sha256sum": "cat >/dev/null",
    # Installing Docker is what makes `docker compose version` start working.
    "apt-get": 'touch "$STATE/docker"',
    "curl": """
case "$*" in
    *api/system/status*) echo '{"status":"UP"}' ;;
    *) while [ "$1" != -o ]; do shift; done; echo jar > "$2" ;;
esac""",
    "docker": """
case "$*" in
    "compose version") [ -e "$STATE/docker" ] ;;
    *" port "*) echo 0.0.0.0:9000 ;;
    *" exec "*) [ ! -e "$STATE/plugin" ] || echo /plugins/sonar-rust-plugin-1.jar ;;
    *" cp "*) touch "$STATE/plugin" ;;
esac""",
}


class SonarqubeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conf = self.root / "conf"
        self.log = self.root / "calls"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, body in FAKES.items():
            fake = bin_dir / name
            fake.write_text(f'#!/bin/sh\necho "{name} $*" >> "$STATE/calls"\n{body}\n')
            fake.chmod(0o755)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STATE": str(self.root),
            "SONARQUBE_DIR": str(self.conf),
        }

    def run_script(self, *args):
        self.log.write_text("")
        result = subprocess.run([str(SCRIPT), *args], env=self.env, capture_output=True, text=True, timeout=30)
        return result, self.log.read_text()

    def test_first_run_does_every_step(self):
        (self.root / "bin" / "docker").rename(self.root / "docker.later")
        # Docker is absent until apt-get "installs" it.
        apt = self.root / "bin" / "apt-get"
        apt.write_text(apt.read_text() + f'[ ! -e "{self.root}/docker.later" ] || mv "{self.root}/docker.later" "{self.root}/bin/docker"\n')
        self.env["PATH"] = f"{self.root / 'bin'}:/usr/bin:/bin"
        if Path("/usr/bin/docker").exists():
            self.skipTest("a real docker is on PATH")

        result, calls = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("apt-get install -y docker.io docker-cli docker-compose", calls)
        self.assertIn("up -d", calls)
        self.assertIn("restart sonarqube", calls)
        self.assertIn('"0.0.0.0:9000:9000"', (self.conf / "compose.yaml").read_text())
        self.assertIn("${POSTGRES_PASSWORD}", (self.conf / "compose.yaml").read_text())
        self.assertRegex((self.conf / ".env").read_text(), r"^POSTGRES_PASSWORD=[0-9a-f]{48}\n$")
        self.assertEqual((self.conf / ".env").stat().st_mode & 0o777, 0o600)

    def test_second_run_only_starts(self):
        (self.root / "docker").touch()
        self.run_script()
        password = (self.conf / ".env").read_text()

        result, calls = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("up -d", calls)
        for attempted in ("apt-get", "tee ", "curl", " cp ", "restart"):
            self.assertNotIn(attempted, calls)
        self.assertEqual((self.conf / ".env").read_text(), password)

    def test_bad_checksum_installs_no_plugin(self):
        (self.root / "docker").touch()
        sha = self.root / "bin" / "sha256sum"
        sha.write_text("#!/bin/sh\ncat >/dev/null\nexit 1\n")

        result, calls = self.run_script()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum", result.stderr)
        self.assertNotIn(" cp ", calls)

    def test_unknown_argument_changes_nothing(self):
        result, calls = self.run_script("--nope")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(calls, "")


if __name__ == "__main__":
    unittest.main()
