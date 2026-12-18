"""Unit tests for scripts/ovpn.py. Network, subprocess, clock and signals are all faked."""

import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ovpn.py"
spec = importlib.util.spec_from_file_location("ovpn", SCRIPT)
ovpn = importlib.util.module_from_spec(spec)
sys.modules["ovpn"] = ovpn
spec.loader.exec_module(ovpn)


def fake_response(payload=None, chunks=None):
    resp = mock.Mock()
    resp.text = json.dumps(payload)
    resp.iter_content.return_value = chunks or []
    return resp


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name


class TestExecute(unittest.TestCase):
    def make_popen(self, lines, return_code):
        popen = mock.Mock()
        popen.stdout = io.StringIO("".join(lines))
        popen.wait.return_value = return_code
        return popen

    def test_output_lines_are_yielded_in_order(self):
        popen = self.make_popen(["one\n", "two\n"], 0)

        with mock.patch.object(ovpn.subprocess, "Popen", return_value=popen):
            result = list(ovpn.execute(["cmd"]))

        self.assertEqual(result, ["one\n", "two\n"])

    def test_nonzero_exit_raises_called_process_error(self):
        popen = self.make_popen(["one\n"], 3)

        with mock.patch.object(ovpn.subprocess, "Popen", return_value=popen):
            with self.assertRaises(subprocess.CalledProcessError) as ctx:
                list(ovpn.execute(["cmd"]))

        self.assertEqual(ctx.exception.returncode, 3)


class TestCheckNordvpnStatus(unittest.TestCase):
    def test_protected_connection_returns_true(self):
        payload = {"protected": True, "isp": "Nord", "ip": "1.2.3.4",
                   "city": "Dallas", "state_code": "TX", "zip_code": "75201"}

        with mock.patch.object(ovpn.requests, "get", return_value=fake_response(payload)):
            result = ovpn.check_nordvpn_status()

        self.assertIs(result, True)

    def test_unprotected_connection_returns_false(self):
        with mock.patch.object(
            ovpn.requests, "get", return_value=fake_response({"protected": False})
        ):
            result = ovpn.check_nordvpn_status()

        self.assertIs(result, False)

    def test_protected_connection_logs_location(self):
        payload = {"protected": True, "isp": "Nord", "ip": "1.2.3.4",
                   "city": "Dallas", "state_code": "TX", "zip_code": "75201"}

        with mock.patch.object(ovpn.requests, "get", return_value=fake_response(payload)):
            with self.assertLogs(ovpn.logger, "INFO") as logs:
                ovpn.check_nordvpn_status()

        self.assertIn("1.2.3.4", logs.output[0])
        self.assertIn("Dallas, TX 75201", logs.output[0])

    def test_status_request_targets_insights_url(self):
        with mock.patch.object(
            ovpn.requests, "get", return_value=fake_response({"protected": False})
        ) as get:
            ovpn.check_nordvpn_status()

        get.assert_called_once_with(ovpn.NORDVPN_INSIGHTS_URL)


class TestUpdateOvpnFiles(TempDirTestCase):
    def make_zip_bytes(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("ovpn_udp/us1234.nordvpn.com.udp.ovpn", "client")
        data = buf.getvalue()
        return [data[:10], data[10:]]

    def test_zip_is_extracted_into_config_dir(self):
        config_dir = os.path.join(self.tmp, "ovpn")
        resp = fake_response(chunks=self.make_zip_bytes())

        with mock.patch.object(ovpn.requests, "get", return_value=resp):
            ovpn.update_ovpn_files(self.tmp, config_dir)

        extracted = os.path.join(config_dir, "ovpn_udp", "us1234.nordvpn.com.udp.ovpn")
        self.assertEqual(Path(extracted).read_text(), "client")

    def test_zip_is_saved_in_save_dir(self):
        resp = fake_response(chunks=self.make_zip_bytes())

        with mock.patch.object(ovpn.requests, "get", return_value=resp):
            ovpn.update_ovpn_files(self.tmp, os.path.join(self.tmp, "ovpn"))

        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "ovpn.zip")))

    def test_download_is_streamed_from_configs_url(self):
        resp = fake_response(chunks=self.make_zip_bytes())

        with mock.patch.object(ovpn.requests, "get", return_value=resp) as get:
            ovpn.update_ovpn_files(self.tmp, os.path.join(self.tmp, "ovpn"))

        get.assert_called_once_with(ovpn.NORDVPN_CONFIGS_URL, stream=True)

    def test_invalid_zip_raises_bad_zip_file(self):
        resp = fake_response(chunks=[b"not a zip"])

        with mock.patch.object(ovpn.requests, "get", return_value=resp):
            with self.assertRaises(zipfile.BadZipFile):
                ovpn.update_ovpn_files(self.tmp, os.path.join(self.tmp, "ovpn"))


class TestGetRecommendedServer(unittest.TestCase):
    def recommend(self, hostnames):
        payload = [{"hostname": h} for h in hostnames]
        with mock.patch.object(ovpn.requests, "get", return_value=fake_response(payload)):
            return ovpn.get_recommended_server()

    def test_first_us_server_is_returned(self):
        result = self.recommend(["de1234.nordvpn.com", "us5678.nordvpn.com", "us9999.nordvpn.com"])

        self.assertEqual(result, "us5678.nordvpn.com")

    def test_no_us_server_returns_last_hostname(self):
        result = self.recommend(["de1234.nordvpn.com", "fr4321.nordvpn.com"])

        self.assertEqual(result, "fr4321.nordvpn.com")

    def test_empty_list_returns_none(self):
        result = self.recommend([])

        self.assertIsNone(result)

    def test_request_targets_recommendations_url(self):
        with mock.patch.object(ovpn.requests, "get", return_value=fake_response([])) as get:
            ovpn.get_recommended_server()

        get.assert_called_once_with(ovpn.NORDVPN_SERVERS_URL)


class TestRunOpenvpn(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.config = os.path.join(self.tmp, "server.ovpn")
        Path(self.config).write_text("client")
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.creds_seen = {}

    def fake_execute(self, lines, error=None):
        def _execute(command):
            creds_path = command[command.index("--auth-user-pass") + 1]
            self.creds_seen["path"] = creds_path
            self.creds_seen["text"] = Path(creds_path).read_text()
            self.creds_seen["command"] = command
            yield from lines
            if error:
                raise error

        return _execute

    def run_with(self, lines, error=None):
        env = {"NORD_USER": "alice", "NORD_PASS": "secret"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ovpn, "execute", self.fake_execute(lines, error)), \
                mock.patch.object(ovpn.time, "sleep") as sleep, \
                mock.patch.object(ovpn, "check_nordvpn_status") as check:
            ovpn.run_openvpn(self.config, self.tmp, "/bin/openvpn", "us1.nordvpn.com")
        return sleep, check

    def test_missing_config_exits_with_code_2(self):
        os.remove(self.config)

        with self.assertRaises(SystemExit) as ctx:
            ovpn.run_openvpn(self.config, self.tmp, "/bin/openvpn", "us1.nordvpn.com")

        self.assertEqual(ctx.exception.code, 2)

    def test_credentials_file_holds_user_and_password(self):
        self.run_with([])

        self.assertEqual(self.creds_seen["text"], "alice\nsecret")

    def test_credentials_file_is_removed_after_run(self):
        self.run_with([])

        self.assertFalse(os.path.exists(self.creds_seen["path"]))

    def test_credentials_file_is_removed_when_openvpn_fails(self):
        error = subprocess.CalledProcessError(1, "openvpn")

        with self.assertRaises(subprocess.CalledProcessError):
            self.run_with([], error=error)

        self.assertFalse(os.path.exists(self.creds_seen["path"]))

    def test_command_passes_config_and_binary(self):
        self.run_with([])

        command = self.creds_seen["command"]
        self.assertEqual(command[0], "/bin/openvpn")
        self.assertEqual(command[command.index("--config") + 1], self.config)

    def test_initialization_line_triggers_status_check(self):
        sleep, check = self.run_with(["x" * 20 + "Initialization Sequence Completed\n"])

        sleep.assert_called_once_with(5)
        check.assert_called_once_with()

    def test_other_output_does_not_trigger_status_check(self):
        sleep, check = self.run_with(["some other line\n"])

        check.assert_not_called()

    def test_sigterm_handler_is_restored_after_run(self):
        before = signal.getsignal(signal.SIGTERM)

        self.run_with([])

        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_sigterm_during_run_exits_with_128_plus_signal(self):
        def _execute(command):
            signal.raise_signal(signal.SIGTERM)
            yield ""

        env = {"NORD_USER": "alice", "NORD_PASS": "secret"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(ovpn, "execute", _execute):
            with self.assertRaises(SystemExit) as ctx:
                ovpn.run_openvpn(self.config, self.tmp, "/bin/openvpn", None)

        self.assertEqual(ctx.exception.code, 128 + signal.SIGTERM)


class TestMain(TempDirTestCase):
    def run_main(self, argv, config_exists=True, recommended="us1111.nordvpn.com"):
        with mock.patch.object(ovpn, "get_recommended_server", return_value=recommended) as rec, \
                mock.patch.object(ovpn.os.path, "isfile", return_value=config_exists), \
                mock.patch.object(ovpn, "update_ovpn_files") as update, \
                mock.patch.object(ovpn, "run_openvpn") as run:
            ovpn.main(argv)
        return rec, update, run

    def test_no_args_uses_recommended_server_and_udp_default_dirs(self):
        rec, update, run = self.run_main([])

        expected = os.path.join(
            ovpn.DEFAULT_OVPN_ZIP_SAVE_DIR, "ovpn", "ovpn_udp", "us1111.nordvpn.com.udp.ovpn"
        )
        run.assert_called_once_with(
            expected, ovpn.DEFAULT_OVPN_TEMP_DIR, ovpn.DEFAULT_OVPN_BIN_PATH, "us1111.nordvpn.com"
        )

    def test_explicit_server_skips_recommendation(self):
        rec, update, run = self.run_main(["--server", "us2222.nordvpn.com", "--save-dir", self.tmp])

        rec.assert_not_called()
        self.assertEqual(run.call_args.args[3], "us2222.nordvpn.com")

    def test_tcp_flag_selects_tcp_config(self):
        rec, update, run = self.run_main(["--tcp", "--save-dir", self.tmp])

        expected = os.path.join(self.tmp, "ovpn", "ovpn_tcp", "us1111.nordvpn.com.tcp.ovpn")
        self.assertEqual(run.call_args.args[0], expected)

    def test_custom_dirs_and_bin_path_are_passed_through(self):
        rec, update, run = self.run_main(
            ["--temp-dir", "/t", "--save-dir", self.tmp, "--bin-path", "/b/openvpn"]
        )

        self.assertEqual(run.call_args.args[1:3], ("/t", "/b/openvpn"))

    def test_existing_config_skips_download(self):
        rec, update, run = self.run_main(["--save-dir", self.tmp], config_exists=True)

        update.assert_not_called()

    def test_missing_config_downloads_updated_files(self):
        rec, update, run = self.run_main(["--save-dir", self.tmp], config_exists=False)

        update.assert_called_once_with(self.tmp, os.path.join(self.tmp, "ovpn"))


if __name__ == "__main__":
    unittest.main()
