# Google backups

This guide takes you from no Google Cloud project to [`backup_gmail.py`](../scripts/backup_gmail.py) and [`backup_gcal.py`](../scripts/backup_gcal.py) running every night. It also covers [`backup_youtube.py`](../scripts/backup_youtube.py), which needs only steps 1 to 3 and then [YouTube playlists](#youtube-playlists). For Gmail and Calendar, at the end you have:

- a Google Cloud project with the APIs enabled and an OAuth app in **Personal** mode
- a read-only sign-in for each script, with every secret in `pass`
- encrypted, incremental backups on the NAS, Google Drive and Dropbox, in [restic](https://restic.net) repositories
- an [rclone](https://rclone.org/) config, encrypted, with a remote for each cloud store
- a systemd timer for each script

Each script's docstring has more on how it works and how to import a restored backup into a mail or calendar app.

Google, Dropbox and rclone details were checked against their documentation on 2026-12-24. Consoles and prompts change from time to time, so trust what you see over this page. The console, gcloud, rclone and timer steps haven't been run end to end from this guide.

## Contents

- [Costs and limits](#costs-and-limits)
- [1. Install the tools](#1-install-the-tools)
- [2. Create the project and OAuth client](#2-create-the-project-and-oauth-client)
- [3. Rename the project and enable the APIs](#3-rename-the-project-and-enable-the-apis)
- [4. Create the encryption passwords](#4-create-the-encryption-passwords)
- [5. Set up the destinations](#5-set-up-the-destinations)
- [6. Write the configs](#6-write-the-configs)
- [7. Sign in and run the first backups](#7-sign-in-and-run-the-first-backups)
- [8. Schedule the backups](#8-schedule-the-backups)
- [9. Check on them and restore](#9-check-on-them-and-restore)
- [YouTube playlists](#youtube-playlists)
- [Troubleshooting](#troubleshooting)
- [Remove access](#remove-access)

## Costs and limits

The APIs cost nothing on Google's default Standard Tier, and you don't need to link a billing account. Google's [Gmail](https://developers.google.com/workspace/gmail/api/reference/quota) and [Calendar](https://developers.google.com/workspace/calendar/api/guides/quotas) quota pages announce charges from 2027-04-01 for the opt-in Scaled Tier only.

| API | Limit per user | What it means here |
|---|---|---|
| Gmail | 6,000 quota units per minute. Downloading one message costs 60. | The script downloads about 90 messages a minute, so the first run takes about 2 hours per 10,000 messages. |
| Calendar | 600 requests per minute | Not a concern: one request returns up to 2,500 events. |

## 1. Install the tools

Run these on the machine that runs the backups (`globule`).

1. Install the packages, plus [uv](https://docs.astral.sh/uv/) if it's missing:

   ```sh
   sudo apt install gnupg jq pass rclone restic
   ```

2. Check that the scripts run. Each command prints a commented config:

   ```sh
   backup_gmail.py example-config
   backup_gcal.py example-config
   ```

   This assumes the repository's `scripts/` directory is on your `PATH`, as it is with encamp. Otherwise run them as `scripts/backup_gmail.py` from the repository root.

## 2. Create the project and OAuth client

One project and one OAuth client serve all the scripts and rclone. Each script still gets its own sign-in, limited to its own read-only scope.

This is the one Google step done in the console: [gcloud](https://cloud.google.com/sdk/gcloud) has no command that sets up **Personal** mode (Google's setup for an app that only you use) or creates a Desktop app client. Personal mode needs no domain, home page, privacy policy, publishing or verification, and its sign-ins don't expire after 7 days.

1. Open <https://console.cloud.google.com/auth/overview/personal>, signed in **as the Google account you're backing up**. A Personal mode app accepts sign-ins only from the account that created it.
2. Leave **Select Project** on **Create a new project**. It names the project `personal-mode-app`; [step 3](#3-rename-the-project-and-enable-the-apis) renames it.
3. Set **Application type** to **Desktop app**, and finish.
4. Choose **Download JSON** for the new client. The full secret is shown only once. If you aren't offered the download, create another **Desktop app** client under **Clients**.

> [!IMPORTANT]
> Don't set the app up as **External** under **Branding** or **Audience**. The choice is permanent: an External project can't be switched to Personal, so you'd have to start again with a new project.

Keep the file in `pass`, like other Google Cloud keys, and delete the download:

```sh
pass insert -m gcp/backup-scripts.json < ~/Downloads/client_secret_<id>.json
pass show gcp/backup-scripts.json | cmp - ~/Downloads/client_secret_<id>.json && shred -u ~/Downloads/client_secret_<id>.json
```

The Gmail and Calendar scripts read this entry through their `credentials` setting, and `backup_youtube.py` reads it by default. To use a plain file instead, set `credentials`, or pass `--credentials`, with its path. Google deletes OAuth clients that go unused for six months, and emails you 30 days before.

## 3. Rename the project and enable the APIs

[Install the gcloud CLI](https://cloud.google.com/sdk/docs/install), then run these in one shell.

1. Sign in with the same account as in step 2, and get the project ID from the client file:

   ```sh
   gcloud auth login
   project=$(pass show gcp/backup-scripts.json | jq -r .installed.project_id)
   ```

2. Rename the project from `personal-mode-app` to `backups`, or any name you like:

   ```sh
   gcloud projects update "$project" --name=backups
   gcloud projects describe "$project" --format="value(name)"   # backups
   ```

   Only the name changes. The project ID is permanent; Google generates it, and the ones seen so far don't contain `personal-mode-app`.

3. Enable the APIs:

   ```sh
   gcloud services enable gmail.googleapis.com calendar-json.googleapis.com drive.googleapis.com youtube.googleapis.com --project="$project"
   ```

`drive.googleapis.com` is only for the Google Drive destination ([step 4](#google-drive)).

## 4. Create the encryption passwords

Your backups hold your mail and calendars, and they sit on the NAS, Google Drive and Dropbox. The scripts encrypt everything before uploading it, so that access to those places doesn't expose it. There's no unencrypted option.

restic encrypts each repository with a password. Create one for each script in `pass`:

```sh
pass generate --no-symbols backup-gmail/restic-password 40
pass generate --no-symbols backup-gcal/restic-password 40
```

> [!IMPORTANT]
> Save a copy of both passwords somewhere off `globule`, such as Bitwarden. Without them the backups can never be decrypted.

## 5. Set up the destinations

Each script updates all of its destinations. A run counts as successful only when all of them succeed.

### NAS

Mount the share, then create one directory for each script. The scripts refuse to create them, so that an unmounted share is caught.

```sh
mkdir -p /mnt/net/apothiki/Backups/gmail /mnt/net/apothiki/Backups/gcal
```

### Set up rclone

[rclone](https://rclone.org/) uploads the backups to Google Drive and Dropbox. Each connection is a **remote**, stored with its sign-in token in `~/.config/rclone/rclone.conf`. Encrypt that file, because the tokens give access to your cloud storage.

If `rclone listremotes` already shows the remotes you want, skip to [Check the remotes](#check-the-remotes).

1. Create a password for the config in `pass`. If `pass show rclone/config` already prints one, keep it: a new password can't open an existing config.

   ```sh
   pass generate --no-symbols rclone/config 40
   ```

2. Tell rclone how to read it. encamp's zsh config already sets this; otherwise add it to your shell's startup file:

   ```sh
   export RCLONE_PASSWORD_COMMAND='/usr/bin/pass rclone/config'
   ```

3. Encrypt the config. Run `rclone config`, then choose `s` (**Set configuration password**) → `a` (**Add Password**). Enter the output of `pass show rclone/config` twice, then `q` to go back and `q` to quit. If the menu offers **Change Password** and **Unencrypt**, it's already encrypted.

> [!IMPORTANT]
> If you lose this password, the config can't be recovered. You'd have to create each remote again.

**Signing in from a headless machine.** Adding a remote opens a browser and waits on port 53682. If the machine has no browser, connect to it from your desktop with this, run `rclone config` in that session, answer yes to the web browser question, and open the printed `http://127.0.0.1:53682/...` URL on your desktop:

```sh
ssh -L localhost:53682:localhost:53682 <machine>
```

**With encamp**, `rclone.conf` is a link into `~/.local/share/encamp`. After adding remotes, share them with your other machines:

```sh
encamp sync push "Add rclone remotes"
```

rclone also rewrites this file when it refreshes a token, so `encamp status` can show it as modified.

### Google Drive

> [!IMPORTANT]
> A copy in the Google account you're backing up is lost along with that account. Keep the other destinations too.

rclone needs your own OAuth client: its shared one is being retired during 2026. Use the one from [step 2](#2-create-the-project-and-oauth-client), with the Drive API enabled ([step 3](#3-rename-the-project-and-enable-the-apis)). Because the app is in Personal mode, the copies go to the same Google account.

1. Have the client file in `pass` ([step 2](#2-create-the-project-and-oauth-client)).

2. Run `rclone config`, choose `n` (**New remote**), and answer:

   | Prompt | Answer |
   |---|---|
   | `name>` | `gdrive` |
   | `Storage>` | `drive` |
   | `client_id>` | Output of `pass show gcp/backup-scripts.json \| jq -r .installed.client_id` |
   | `client_secret>` | Output of `pass show gcp/backup-scripts.json \| jq -r .installed.client_secret` |
   | `scope>` | `drive.file` (**Access to files created by rclone only**) |
   | Anything else | Press Enter for the default |

3. When asked about using a web browser, answer yes, and sign in with the account that created the project.

With `drive.file`, rclone sees only what this client created. Let it create the `Backups` folder itself, or you get a second folder with the same name. If you later change the client, rclone no longer sees the old backups.

### Dropbox

Create your own Dropbox app, so that the remote can reach only one folder.

1. Open the [Dropbox App Console](https://www.dropbox.com/developers/apps/create) and create an app:

   | Field | Value |
   |---|---|
   | API | **Dropbox API** |
   | Type of access | **App folder** |
   | Name | Any name that's free across Dropbox, such as `<yourname>-backups` |

2. On the **Permissions** tab, tick these and choose **Submit**. Do this before you sign in: a token only carries the permissions that were set when it was issued.
   - `account_info.read`
   - `files.metadata.write`
   - `files.content.write`
   - `files.content.read`
   - `sharing.write`
3. On the **Settings** tab, add the redirect URI `http://localhost:53682/`.
4. Copy the **App key** and **App secret** from the same tab:

   ```sh
   pass insert rclone/dropbox-app-key
   pass insert rclone/dropbox-app-secret
   ```

5. Run `rclone config`, choose `n`, and answer:

   | Prompt | Answer |
   |---|---|
   | `name>` | `dropbox` |
   | `Storage>` | `dropbox` |
   | `client_id>` | Output of `pass show rclone/dropbox-app-key` |
   | `client_secret>` | Output of `pass show rclone/dropbox-app-secret` |
   | Anything else | Press Enter for the default |

6. When asked about using a web browser, answer yes, then sign in and allow the app.

With **App folder** access, the remote's root is `Apps/<app name>/` in your Dropbox, so `dropbox:Backups/gmail` is `Apps/<app name>/Backups/gmail`.

### Check the remotes

```sh
rclone listremotes                  # gdrive: and dropbox:
rclone mkdir gdrive:Backups/gmail
rclone mkdir gdrive:Backups/gcal
rclone mkdir dropbox:Backups/gmail
rclone mkdir dropbox:Backups/gcal
rclone lsd gdrive:Backups
rclone lsd dropbox:Backups
rclone about gdrive:                # free space
rclone about dropbox:
```

Make sure each has room for one copy of your mail. The calendars take little beside it.

If a sign-in stops working, renew it with `rclone config reconnect gdrive:` (or `dropbox:`).

## 6. Write the configs

1. Create both files. This overwrites nothing:

   ```sh
   mkdir -p ~/.config/backup-gmail ~/.config/backup-gcal
   [ -e ~/.config/backup-gmail/config.toml ] || backup_gmail.py example-config > ~/.config/backup-gmail/config.toml
   [ -e ~/.config/backup-gcal/config.toml ]  || backup_gcal.py example-config  > ~/.config/backup-gcal/config.toml
   ```

   If encamp manages your configs, edit them in your encamp working copy instead.

2. In each file, change these:

   | Setting | Value |
   |---|---|
   | `path` of the `nas` destination | `/mnt/net/apothiki/Backups/gmail` or `.../gcal` |
   | The `gdrive` destination | Keep it |
   | A `dropbox` destination | Add the block below |

The Dropbox block for the Gmail config. In the gcal config, use `dropbox:Backups/gcal`:

```toml
[[destinations]]
name = "dropbox"
type = "rclone"
remote = "dropbox:Backups/gmail"
```

Delete the block of any destination you don't set up: a missing one fails the run.

A Gmail config with `user`, `password` and `host` is from the older app password version, and fails with `missing required key`. Follow **Moving from an app password** in the [`backup_gmail.py`](../scripts/backup_gmail.py) docstring. Your downloaded mail carries over.

### Move from dated archives

A config with `[encryption]` and `[archive]` sections is from the version that uploaded a whole `.tar.gz` archive each time, and fails with `missing required key 'restic'`. Downloaded mail carries over.

1. Install restic and create the passwords ([step 4](#4-create-the-encryption-passwords)).
2. In each config, replace the `[encryption]` and `[archive]` sections with this. For Calendar, use `backup-gcal` and `keep_last = 30`:

   ```toml
   [restic]
   password = "pass:backup-gmail/restic-password"
   keep_last = 1
   ```

   Delete any `rclone_args` lines. A destination with `type = "rsync"` becomes `type = "sftp"`, with a `target` such as `user@host:/backups/gmail`.
3. Make sure each destination has room for the new repository beside the old archives (`rclone about gdrive:`).
4. Run `backup_gmail.py run` and `backup_gcal.py run`. They create the repositories in the same folders as before; the first Gmail run uploads the whole mailbox to each.
5. [Restore](#restore) from each destination to check it.
6. Delete the old archives, which the scripts no longer touch. The old Calendar archives are your only history from before the move, so keep them as long as you might need it.

   ```sh
   rm /mnt/net/apothiki/Backups/gmail/gmail-*.tar.gz.gpg
   rclone delete gdrive:Backups/gmail --include "/gmail-*.tar.gz.gpg" --drive-use-trash=false
   rclone delete dropbox:Backups/gmail --include "/gmail-*.tar.gz.gpg"
   ```

   For Calendar, replace `gmail` with `gcal`. With age, the names end in `.age`. Dropbox keeps deleted files recoverable for a while.

   To read an old archive, decrypt and unpack it: `gpg -d <archive> | tar xz`, or `age -d -i <key file> <archive> | tar xz`.

## 7. Sign in and run the first backups

1. Sign in once for each script, with the account that created the project.

   ```sh
   backup_gmail.py auth
   backup_gcal.py auth
   ```

   Each saves its refresh token to `pass` (`backup-gmail/refresh-token`, `backup-gcal/refresh-token`).

   On a machine without a browser, run `backup_gmail.py auth --port 8765`, connect from your desktop with `ssh -L 8765:127.0.0.1:8765 <machine>`, and open the printed URL there.

2. See what will be backed up:

   ```sh
   backup_gmail.py folders
   backup_gcal.py calendars
   ```

   To leave something out, add its name to `exclude`.

3. Rehearse, then back up:

   ```sh
   backup_gcal.py run --dry-run
   backup_gcal.py run
   backup_gmail.py run --dry-run
   backup_gmail.py run
   ```

   The first Gmail run of a large mailbox takes hours ([Costs and limits](#costs-and-limits)). You can stop it with Ctrl+C: progress is saved, and the next run resumes.

> [!IMPORTANT]
> The downloaded mail in `~/.local/state/backup-gmail/` is **not** encrypted. Keep it on an encrypted disk.

## 8. Schedule the backups

Each script has a service and a timer: Gmail runs at 02:00 and Calendar at 02:30, each delayed by up to 15 minutes. With `Persistent=true`, a run missed while the machine was off starts at the next boot.

The units are part of [encamp](https://github.com/1npo/encamp), in `configs/user/systemd/.config/systemd/user/`. On `globule`, after [step 7](#7-sign-in-and-run-the-first-backups):

```sh
encamp sync pull
encamp apply lan-services services
```

`apply` asks whether to start each service and timer. Answering yes to a `.service` runs that backup right away.

Without encamp, create the files yourself in `~/.config/systemd/user/`. This is `backup-gmail.service`; for `backup-gcal.service`, change the description and script name:

```ini
[Unit]
Description=Encrypted backup of Gmail (backup_gmail.py from 1npo/scripts)

[Service]
Type=oneshot
# rclone's config is encrypted, and the shell's environment doesn't reach services.
Environment="RCLONE_PASSWORD_COMMAND=/usr/bin/pass rclone/config"
ExecStart=%h/.local/bin/uv run --script %h/.local/bin/scripts/scripts/backup_gmail.py run
TimeoutStartSec=infinity
Nice=10
```

This is `backup-gmail.timer`; for `backup-gcal.timer`, change the description and use `02:30:00`:

```ini
[Unit]
Description=Back up Gmail once a day

[Timer]
OnCalendar=*-*-* 02:00:00
RandomizedDelaySec=15min
Persistent=true

[Install]
WantedBy=timers.target
```

Then:

1. Without encamp, enable the timers and let them run while you're logged out. `encamp apply` does this for you.

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now backup-gmail.timer backup-gcal.timer
   sudo loginctl enable-linger "$USER"
   ```

2. Run each service once. This is the real test, because a service sees less of your environment than your shell does:

   ```sh
   systemctl --user start backup-gcal.service
   systemctl --user start backup-gmail.service
   journalctl --user -u backup-gcal.service -u backup-gmail.service -n 50
   ```

3. After every reboot of `globule`, unlock your GPG key once, so that the services can read `pass`:

   ```sh
   pass show gcp/backup-scripts.json > /dev/null
   ```

   This relies on `gpg-agent` caching the passphrase until the next reboot, as encamp's `gpg-agent.conf` does (`default-cache-ttl` and `max-cache-ttl`). With GnuPG's default cache times, the nightly runs fail.

> [!IMPORTANT]
> Neither script notifies you when it fails. Check the timers now and then.

## 9. Check on them and restore

```sh
systemctl --user list-timers 'backup-g*'              # next and last run
systemctl --user --failed                             # services whose last run failed
journalctl --user -u backup-gmail.service --since -7d
ls -l /mnt/net/apothiki/Backups/gmail /mnt/net/apothiki/Backups/gcal
```

Each run uploads only the data a repository doesn't already have. A run with nothing new adds no snapshot.

| | Gmail | Calendar |
|---|---|---|
| A snapshot holds | All mail downloaded so far, including mail since deleted from Gmail | The calendars as they were at that moment |
| Snapshots kept (`keep_last`) | 1 | 30, which is how far back you can undo a deletion |
| Added when | New mail arrives (an edited draft counts) | An event or calendar changes, not when Google rewrites a timestamp or you change how a calendar is displayed |

To see or verify a repository (`backup_gcal.py` takes the same commands):

```sh
backup_gmail.py restic nas snapshots
backup_gmail.py restic nas check                      # add --read-data to verify every byte
```

### Restore

Try this once after the first backup, to prove that it works:

```sh
backup_gmail.py restore nas ./gmail                   # or gdrive, dropbox
backup_gcal.py restore nas ./gcal                     # add --snapshot <id> for an earlier state
```

Both need the config and the restic password. The restored files aren't encrypted.

Without the config, run restic with the password on any machine:

```sh
restic -r rclone:gdrive:Backups/gmail restore latest --target ./gmail
restic -r rclone:gdrive:Backups/gcal dump latest gcal.tar > gcal.tar
```

## YouTube playlists

`backup_youtube.py` downloads the public and unlisted videos in your playlists, one folder for each playlist. It doesn't encrypt, upload or delete anything: the videos are only where you save them.

It uses two tools, and only the first knows who you are:

| Tool | Does | Signed in |
|---|---|---|
| [YouTube Data API](https://developers.google.com/youtube/v3) | Lists your playlists and the links of their videos | Yes, read-only |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | Downloads those videos | No |

So private and deleted videos are reported and skipped, and Watch later, which the API doesn't offer, isn't backed up. Videos that need a sign-in to watch, such as age-restricted ones, fail.

### Set it up

First do steps [1](#1-install-the-tools), [2](#2-create-the-project-and-oauth-client) and [3](#3-rename-the-project-and-enable-the-apis). Then, on `globule`:

1. Install ffmpeg and [Deno](https://docs.deno.com/runtime/getting_started/installation/):

   ```sh
   sudo apt install ffmpeg
   curl -fsSL https://deno.land/install.sh | sh
   ```

   YouTube downloads need a JavaScript runtime: Deno 2.3 or newer, or Node 22 or newer. Debian 13's `nodejs` package is too old, and the script doesn't check versions. Open a new shell so that `deno` is on your `PATH`.

2. Sign in once, with the account that created the project. The refresh token is saved to `pass` (`backup-youtube/refresh-token`).

   ```sh
   backup_youtube.py --auth
   ```

   Without a browser, run `backup_youtube.py --auth --port 8765`, connect from your desktop with `ssh -L 8765:127.0.0.1:8765 <machine>`, and open the printed URL there.

### Download

Create the destination on the NAS, then list your playlists and download one as a test:

```sh
mkdir -p /mnt/net/apothiki/Backups/youtube
backup_youtube.py --list
backup_youtube.py --state-dir /mnt/net/apothiki/Backups/youtube -p "<playlist name>"
```

Run it with no `-p` to choose from a numbered list, or with `--all` for every playlist, including **Liked videos**. Later runs skip what's already there. Videos you remove from YouTube or from a playlist stay on disk.

The script pauses between requests, because YouTube limits signed-out downloads (yt-dlp [estimates](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#youtube) about 300 videos an hour). If videos fail with `This content isn't available, try again later`, wait and run it again.

Without `--state-dir`, videos go to `~/.local/state/backup-youtube/`. Unlike the other scripts, this one creates a missing directory, so check that the share is mounted before you run it.

### Schedule it

encamp has no units for this script, so create them in `~/.config/systemd/user/`.

`backup-youtube.service`:

```ini
[Unit]
Description=Download YouTube playlists (backup_youtube.py from 1npo/scripts)

[Service]
Type=oneshot
# Services don't get your shell's PATH, which is where deno is found.
Environment="PATH=%h/.deno/bin:/usr/local/bin:/usr/bin:/bin"
# Fails the run if the share isn't mounted.
ExecStartPre=/usr/bin/test -d /mnt/net/apothiki/Backups/youtube
ExecStart=%h/.local/bin/uv run --script %h/.local/bin/scripts/scripts/backup_youtube.py --all --state-dir /mnt/net/apothiki/Backups/youtube
TimeoutStartSec=infinity
Nice=10
```

`backup-youtube.timer`:

```ini
[Unit]
Description=Download YouTube playlists once a day

[Timer]
OnCalendar=*-*-* 03:00:00
RandomizedDelaySec=15min
Persistent=true

[Install]
WantedBy=timers.target
```

The service reads `pass`, so it needs your GPG key unlocked, as in [step 8](#8-schedule-the-backups).

Then enable the timer, run the service once, and read its log:

```sh
systemctl --user daemon-reload
systemctl --user enable --now backup-youtube.timer
sudo loginctl enable-linger "$USER"   # run while you're logged out
systemctl --user start backup-youtube.service
journalctl --user -u backup-youtube.service -n 50
```

`start` waits until the downloads finish, which can take hours the first time.

## Troubleshooting

| Message | Cause and fix |
|---|---|
| `Google sign-in failed: invalid_grant` | The sign-in expired or was revoked. Run `auth` again. Changing your Google password revokes the Gmail sign-in. If it happens weekly, the project is an External app in **Testing**, not a Personal one ([step 2](#2-create-the-project-and-oauth-client)). |
| `client_user_mismatch` in the browser | Sign in with the account that created the project. |
| `Gmail API error 403` saying the API is disabled or not used in the project | Enable the API ([step 3](#3-rename-the-project-and-enable-the-apis)), wait a few minutes, and retry. |
| `Gmail API failed <n> times` | Network trouble, a Google outage or a lasting rate limit. Run it again; progress is saved. |
| `pass show <entry>` `timed out` or `failed` in the journal | `gpg-agent` is locked. See [step 8](#8-schedule-the-backups). |
| `wrong password or no key found` | The `password` in the config isn't the one the repository was created with. |
| `doesn't exist. Is the share mounted?` | Mount the NAS share, or create the destination directory. |
| `Couldn't open the repository`, or `restic init failed`, for an rclone remote | Run `rclone lsd <remote>:` in your shell. If that fails, run `rclone config reconnect <remote>:`. If it works, the service is missing `RCLONE_PASSWORD_COMMAND`. |
| `isn't the JSON file of an OAuth client` | `credentials` points at something else, or the client isn't a **Desktop app** ([step 2](#2-create-the-project-and-oauth-client)). |
| `Another backup_gmail.py run is in progress` | Wait for it, for example the first run started by hand. |
| `pass show backup-youtube/refresh-token` `failed` | Run `backup_youtube.py --auth`. |
| `YouTube API error 403` saying the API is disabled or not used in the project | Enable the API ([step 3](#3-rename-the-project-and-enable-the-apis)), wait a few minutes, and retry. |
| `No playlists found` | Sign in again with `--auth`, and choose the account or channel that has the playlists. |
| `Not public, skipped` | The video is private or deleted. The script never downloads these. |
| YouTube downloads start failing | Update yt-dlp: `uv run --upgrade --script scripts/backup_youtube.py --list`, from the repository root. |

A calendar that Google refuses to share is listed in the snapshot's manifest, the rest are still backed up, and the run exits 1. If it's permanent, add it to `exclude`.

## Remove access

- **One machine or both scripts:** remove the app at <https://myaccount.google.com/connections>, and delete the `refresh-token` entries from `pass`.
- **A leaked client secret:** gcloud can't do this. Add a new secret on the client's page under [Clients](https://console.cloud.google.com/auth/clients), replace the `pass` entry with the new JSON file, then delete the old secret. Do the same if you lose the secret. rclone uses this client too, so update it with `rclone config`.
- **rclone:** remove the app at <https://myaccount.google.com/connections> or under [Dropbox's connected apps](https://www.dropbox.com/account/connected_apps), then run `rclone config delete <remote>`.
- **YouTube:** run `systemctl --user disable --now backup-youtube.timer` then run `pass rm backup-youtube/refresh-token`.
- **Everything for Gmail and Calendar:** disable the timers, then delete the Google Cloud project. Get its ID before you remove the `pass` entry.

  ```sh
  systemctl --user disable --now backup-gmail.timer backup-gcal.timer
  gcloud projects delete "$(pass show gcp/backup-scripts.json | jq -r .installed.project_id)"
  ```

  Backups already on the NAS, Google Drive and Dropbox stay where they are.
