#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["requests"]
# ///
"""Connect to NordVPN with OpenVPN, using NordVPN's recommended US server by default.

Downloads NordVPN's OpenVPN configs when the chosen server's config is missing. Reads the
service credentials from the NORD_USER and NORD_PASS environment variables.

Test: uv run --with requests --with pytest pytest tests/unit/scripts/test_ovpn.py
"""

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import typing as t
import zipfile

import requests

logger = logging.getLogger(__name__)
logging.basicConfig(
    level="INFO",
    format="%(asctime)s [ %(levelname)-8s ] %(message)s",
    datefmt="%Y-%m-%d %I:%M:%S %p",
)

match sys.platform:
    case "win32":
        DEFAULT_OVPN_TEMP_DIR = os.path.expandvars(r"%APPDATA%")
        DEFAULT_OVPN_BIN_PATH = "C:/Program Files/OpenVPN/bin/openvpn.exe"
        DEFAULT_OVPN_ZIP_SAVE_DIR = os.path.join("D:/backup/", "")
    case "linux":
        DEFAULT_OVPN_TEMP_DIR = "/tmp"
        DEFAULT_OVPN_BIN_PATH = "/usr/sbin/openvpn"
        DEFAULT_OVPN_ZIP_SAVE_DIR = DEFAULT_OVPN_TEMP_DIR

NORDVPN_CONFIGS_URL = "https://downloads.nordcdn.com/configs/archives/servers/ovpn.zip"
NORDVPN_SERVERS_URL = "https://api.nordvpn.com/v1/servers/recommendations"
NORDVPN_INSIGHTS_URL = "https://api.nordvpn.com/v1/helpers/ips/insights"


def execute(command: list) -> t.Generator[str]:
    popen = subprocess.Popen(command, stdout=subprocess.PIPE, universal_newlines=True)
    assert popen.stdout is not None
    yield from iter(popen.stdout.readline, "")
    popen.stdout.close()
    return_code = popen.wait()
    if return_code:
        raise subprocess.CalledProcessError(return_code, command)


def check_nordvpn_status() -> bool:
    """Check if the user is successfully connected to a NordVPN server"""
    res = requests.get(NORDVPN_INSIGHTS_URL)
    res_data = json.loads(res.text)
    protected = res_data.get("protected")
    isp = res_data.get("isp")
    ip = res_data.get("ip")
    city = res_data.get("city")
    state = res_data.get("state_code")
    zip_code = res_data.get("zip_code")
    if protected is True:
        logger.info(
            f"Connected to NordVPN: IP address is {ip} provided by {isp} in "
            f"{city}, {state} {zip_code}"
        )
    return protected


def update_ovpn_files(save_dir: str, config_base_dir: str):
    """
    Download the set of TCP & UDP OpenVPN configuration files for NordVPN's
    current list of servers.

    Sometimes the recommended server is new and not in the previous ZIP of
    OpenVPN configs.
    """
    ovpn_zip_file = os.path.join(save_dir, "ovpn.zip")
    res = requests.get(NORDVPN_CONFIGS_URL, stream=True)
    logger.info("Downloaded most recent OpenVPN configuration files")
    with open(ovpn_zip_file, mode="wb") as file:
        file.writelines(res.iter_content(chunk_size=10 * 1024))
    with zipfile.ZipFile(ovpn_zip_file, "r") as zip_file:
        zip_file.extractall(config_base_dir)
    logger.info("Updated OpenVPN configuration files")


def get_recommended_server() -> str | None:
    """Get NordVPN's current recommended server"""
    resp = requests.get(NORDVPN_SERVERS_URL)
    data = json.loads(resp.text)
    server = None
    pattern = re.compile(r"us(\d{4}).nordvpn.com")
    for _, item in enumerate(data):
        server = item["hostname"]
        if pattern.match(server):
            break
    if server:
        logger.info(f"Got server recommended by NordVPN: {server}")
    return server


def run_openvpn(
    config_file: str, temp_dir: str, bin_path: str, server_name: str | None
):
    if not os.path.isfile(config_file):
        logger.error(
            "No config files found for server %s, unable to start OpenVPN", server_name
        )
        sys.exit(2)

    logger.info("Running OpenVPN...")
    fd, creds_file = tempfile.mkstemp(prefix="ovpn", dir=temp_dir)

    def _handle_sigterm(signum, frame):
        sys.exit(128 + signum)

    previous_handler = signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        with os.fdopen(fd, "w") as file:
            file.write(f"{os.getenv('NORD_USER')}\n{os.getenv('NORD_PASS')}")
        for output_line in execute(
            [
                bin_path,
                "--mute-replay-warnings",
                "--config",
                config_file,
                "--auth-user-pass",
                creds_file,
            ]
        ):
            logger.info("[ OpenVPN ] %s", output_line.rstrip()[20:])
            if "Initialization Sequence Completed" in output_line:
                time.sleep(5)
                check_nordvpn_status()
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
        os.remove(creds_file)


def main(args: list | None = None):
    server_name = None
    use_tcp = None
    temp_dir = DEFAULT_OVPN_TEMP_DIR
    save_dir = DEFAULT_OVPN_ZIP_SAVE_DIR
    bin_path = DEFAULT_OVPN_BIN_PATH

    parser = argparse.ArgumentParser()
    parser.add_argument("--server", "--s", type=str, action="store", default=None)
    parser.add_argument(
        "--tcp",
        "-t",
        action="store_true",
        default=False,
        help="Connect via TCP (default UDP)",
    )
    parser.add_argument("--temp-dir", action="store", default=DEFAULT_OVPN_TEMP_DIR)
    parser.add_argument("--save-dir", action="store", default=DEFAULT_OVPN_ZIP_SAVE_DIR)
    parser.add_argument("--bin-path", action="store", default=DEFAULT_OVPN_BIN_PATH)

    if args:
        params = parser.parse_args(args)
        server_name = params.server
        use_tcp = params.tcp
        temp_dir = params.temp_dir
        save_dir = params.save_dir
        bin_path = params.bin_path

    server_name: str | None = server_name or get_recommended_server()
    config_base_dir = os.path.join(save_dir, "ovpn")
    config_dir_udp = os.path.join(config_base_dir, "ovpn_udp")
    config_dir_tcp = os.path.join(config_base_dir, "ovpn_tcp")

    if use_tcp:
        server_file = f"{server_name}.tcp.ovpn"
        config_file = os.path.join(config_dir_tcp, server_file)
        logger.info(f"Using TCP config: {config_file}")
    else:
        server_file = f"{server_name}.udp.ovpn"
        config_file = os.path.join(config_dir_udp, server_file)
        logger.info(f"Using UDP config: {config_file}")

    # If there's no configuration file for the provided server, download the most current
    # ZIP of config files from NordVPN. If we're missing a config for a server that was
    # recommended by NordVPN, then the most current ZIP should include the config for that
    # server.
    if not os.path.isfile(config_file):
        logger.warning(
            f"No OpenVPN config file for this NordVPN server: {server_name}. Getting "
            "updated config files..."
        )
        update_ovpn_files(save_dir, config_base_dir)

    run_openvpn(config_file, temp_dir, bin_path, server_name)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        logger.warning("Captured Control-C, quitting.")
        sys.exit(2)
