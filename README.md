# scripts

A collection of various useful scripts

## Scripts

| Script | Description |
|---|---|
| [`backup_gcal.py`](scripts/backup_gcal.py) | Makes encrypted, incremental backups of all your Google Calendars to [restic](https://restic.net) repositories in local, rclone or SFTP destinations. |
| [`backup_gmail.py`](scripts/backup_gmail.py) | Makes encrypted, incremental backups of a whole Gmail account to [restic](https://restic.net) repositories in local, rclone or SFTP destinations. |
| [`backup_nas.py`](scripts/backup_nas.py) | Makes encrypted, incremental backups of a NAS share to one or more [restic](https://restic.net) repositories. |
| [`backup_pass.py`](scripts/backup_pass.py) | Backs up each machine's [pass](https://www.passwordstore.org) store, decrypted, to your Bitwarden vault, and restores it (needs Bitwarden Premium). |
| [`backup_youtube.py`](scripts/backup_youtube.py) | Downloads the public videos in your YouTube playlists, one folder per playlist. |
| [`ovpn.py`](scripts/ovpn.py) | Connects to NordVPN with OpenVPN, using NordVPN's recommended US server by default. |
| [`sonarqube.sh`](scripts/sonarqube.sh) | Sets up and starts a self-hosted [SonarQube](https://docs.sonarsource.com/sonarqube-community-build) Community Build server with Rust analysis on Debian, in Docker. |

## Usage

Run these from the repository root, after [installing](#install). Each script lists its commands and options with `--help`.

```sh
scripts/backup_gmail.py example-config     # print a commented config to start from
scripts/backup_gcal.py run --dry-run       # count events, write nothing
scripts/backup_nas.py status               # latest snapshot, size and disk usage of each repository
scripts/backup_pass.py list                # list the pass backups in your Bitwarden vault
scripts/backup_youtube.py --list           # list your playlists
scripts/ovpn.py --tcp                      # connect over TCP instead of UDP
scripts/sonarqube.sh                       # set up if needed, then start SonarQube on port 9000
```

Apart from `example-config`, these need setup first: a config file and credentials for the backup scripts, a Google sign-in for `backup_youtube.py`, `bw login` for `backup_pass.py`, and the `NORD_USER` and `NORD_PASS` environment variables for `ovpn.py`. `sonarqube.sh` needs only `sudo`; it listens on every interface over plain HTTP, so on a new server change the `admin`/`admin` password right away. The docstring at the top of each script describes what it needs. For full setup guides, see [Google backups](docs/google-backups.md) (Gmail, Calendar and YouTube) and, for the NAS backup destination, [Hetzner Storage Box for restic backups](docs/hetzner-storage-box.md).

## Install

You need [uv](https://docs.astral.sh/uv/), which installs each script's Python dependencies on first run.

```sh
git clone https://github.com/1npo/scripts.git
cd scripts
```

Some scripts also call other programs, such as restic, rclone, gpg, ffmpeg or OpenVPN.

## License

MIT. See [LICENSE](LICENSE).
