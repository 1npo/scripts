# scripts

Personal Python command-line scripts for encrypted backups (Gmail, Google Calendar, a NAS share), YouTube playlist downloads and NordVPN connections.

## Scripts

| Script | Description |
|---|---|
| [`backup_gcal.py`](scripts/backup_gcal.py) | Backs up all your Google Calendars to encrypted archives, uploaded to local, rclone or rsync destinations. |
| [`backup_gmail.py`](scripts/backup_gmail.py) | Backs up a whole Gmail account to encrypted archives, uploaded to local, rclone or rsync destinations. |
| [`backup_nas.py`](scripts/backup_nas.py) | Makes encrypted, incremental backups of a NAS share to one or more [restic](https://restic.net) repositories. |
| [`backup_youtube.py`](scripts/backup_youtube.py) | Downloads the videos in your YouTube playlists, one folder per playlist. |
| [`ovpn.py`](scripts/ovpn.py) | Connects to NordVPN with OpenVPN, using NordVPN's recommended US server by default. |

## Usage

Run these from the repository root, after [installing](#install). Each script lists its commands and options with `--help`.

```sh
scripts/backup_gmail.py example-config     # print a commented config to start from
scripts/backup_gcal.py run --dry-run       # count events, write nothing
scripts/backup_nas.py status               # latest snapshot and size of each repository
scripts/backup_youtube.py --list           # list your playlists
scripts/ovpn.py --tcp                      # connect over TCP instead of UDP
```

Apart from `example-config`, these need setup first: a config file and credentials for the backup scripts, YouTube cookies for `backup_youtube.py`, and the `NORD_USER` and `NORD_PASS` environment variables for `ovpn.py`. The docstring at the top of each script describes what it needs. For the NAS backup destination, see [Hetzner Storage Box for restic backups](docs/hetzner-storage-box.md).

## Install

You need [uv](https://docs.astral.sh/uv/), which installs each script's Python dependencies on first run.

```sh
git clone https://github.com/1npo/scripts.git
cd scripts
```

Some scripts also call other programs, such as age or gpg, restic, ffmpeg or OpenVPN.

## License

MIT. See [LICENSE](LICENSE).
