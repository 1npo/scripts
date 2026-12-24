# Gmail and Google Calendar backups

This guide takes you from no Google Cloud project to [`backup_gmail.py`](../scripts/backup_gmail.py) and [`backup_gcal.py`](../scripts/backup_gcal.py) running every night. At the end you have:

- a Google Cloud project with the APIs enabled and an OAuth app in **Personal** mode
- a read-only sign-in for each script, with every secret in `pass`
- encrypted archives on the NAS, Google Drive and Dropbox
- an [rclone](https://rclone.org/) config, encrypted, with a remote for each cloud store
- a systemd timer for each script

Each script's docstring has more on how it works and how to import a restored backup into a mail or calendar app.

Google, Dropbox and rclone details were checked against their documentation on 2026-12-24. Consoles and prompts change from time to time, so trust what you see over this page. The console, rclone and timer steps haven't been run end to end from this guide.

## Contents

- [Costs and limits](#costs-and-limits)
- [1. Install the tools](#1-install-the-tools)
- [2. Create the project and enable the APIs](#2-create-the-project-and-enable-the-apis)
- [3. Configure the OAuth app](#3-configure-the-oauth-app)
- [4. Create the OAuth client](#4-create-the-oauth-client)
- [5. Create the encryption key](#5-create-the-encryption-key)
- [6. Set up the destinations](#6-set-up-the-destinations)
- [7. Write the configs](#7-write-the-configs)
- [8. Sign in and run the first backups](#8-sign-in-and-run-the-first-backups)
- [9. Schedule the backups](#9-schedule-the-backups)
- [10. Check on them and restore](#10-check-on-them-and-restore)
- [Troubleshooting](#troubleshooting)
- [Remove access](#remove-access)

## Costs and limits

The APIs cost nothing on Google's default Standard Tier, and you don't need to link a billing account. Google's [Gmail](https://developers.google.com/workspace/gmail/api/reference/quota) and [Calendar](https://developers.google.com/workspace/calendar/api/guides/quotas) quota pages announce charges from 2027-04-01 for the opt-in Scaled Tier only.

| API | Limit per user | What it means here |
|---|---|---|
| Gmail | 6,000 quota units per minute. Downloading one message costs 60. | About 100 messages a minute, so 10,000 messages take well over an hour and a half on the first run. |
| Calendar | 600 requests per minute | Not a concern: one request returns up to 2,500 events. |

## 1. Install the tools

Run these on the machine that runs the backups (`globule`).

1. Install the packages, plus [uv](https://docs.astral.sh/uv/) if it's missing:

   ```sh
   sudo apt install age jq pass rclone
   ```

2. Check that the scripts run. Each command prints a commented config:

   ```sh
   backup_gmail.py example-config
   backup_gcal.py example-config
   ```

   This assumes the repository's `scripts/` directory is on your `PATH`, as it is with encamp. Otherwise run them as `scripts/backup_gmail.py` from the repository root.

## 2. Create the project and enable the APIs

One project and one OAuth client serve both scripts. Each script still gets its own sign-in, limited to its own read-only scope.

Sign in to the [Google Cloud console](https://console.cloud.google.com/) **as the Google account you're backing up**. A Personal mode app accepts sign-ins only from the account that created it.

1. Open the project picker at the top of the page → **New project**. Name it, for example `personal-backups`, and create it.
2. Make sure the new project is selected.
3. Go to **APIs & Services** → **Library**, and enable:
   - **Gmail API**
   - **Google Calendar API**
   - **Google Drive API**, for the Google Drive destination ([step 6](#google-drive))

With the [gcloud CLI](https://cloud.google.com/sdk/gcloud), you can do the same from a terminal. Project IDs are unique across all of Google Cloud, so choose your own:

```sh
gcloud auth login
gcloud projects create <project-id> --name=personal-backups
gcloud services enable gmail.googleapis.com calendar-json.googleapis.com --project=<project-id>
gcloud services enable drive.googleapis.com --project=<project-id>   # for the Google Drive destination
```

The rest of the setup has to be done in the console.

## 3. Configure the OAuth app

Use **Personal** mode, Google's setup for an app that only you use. It needs no domain, home page, privacy policy, publishing or verification, and its sign-ins don't expire after 7 days.

1. Open <https://console.cloud.google.com/auth/overview/personal>.
2. Check that the new project is selected, and complete the setup.

> [!IMPORTANT]
> Don't set the app up as **External** under **Branding** or **Audience**. The choice is permanent: an External project can't be switched to Personal, so you'd have to start again with a new project.

## 4. Create the OAuth client

Create a **Desktop app** client named `backup-scripts`, either during the Personal setup or under **Google Auth platform** → **Clients** → **Create client**. In the dialog that shows the new client, choose **Download JSON**. The console shows the full secret only once.

Keep the file in `pass`, like other Google Cloud keys, and delete the download:

```sh
pass insert -m gcp/backup-scripts.json < ~/Downloads/client_secret_<id>.json
pass show gcp/backup-scripts.json | cmp - ~/Downloads/client_secret_<id>.json && shred -u ~/Downloads/client_secret_<id>.json
```

Both scripts read this entry through their `credentials` setting. To use a plain file instead, set `credentials` to its path.

If you lose the secret, add a new one on the client's page in the console, then replace the `pass` entry with the new JSON file. Google deletes OAuth clients that go unused for six months, and emails you 30 days before.

## 5. Create the encryption key

The archives are encrypted with an [age](https://age-encryption.org/) key pair. Both scripts use the same one.

| Key | Looks like | Where to store it | What uses it |
|---|---|---|---|
| Public | `age1...` | `[encryption] recipients` in both configs on `globule`. It isn't secret. | `run`, to encrypt |
| Private | `AGE-SECRET-KEY-1...` | The `pass` entry `age/backup.key`, with a copy in Bitwarden | `restore`, to decrypt |

`age/backup.key` follows the `gcp/<file>` pattern: a whole key file, grouped by what kind of key it is.

Do these steps on a machine other than `globule`, such as your desktop, with `age` installed (`sudo apt install age`).

1. Check whether you already have the entry:

   ```sh
   pass ls age
   ```

   If `backup.key` is listed, keep it and skip to step 3.

2. Store the private key. Use **one** of these:

   - **Create a new key** straight into `pass`, so that it's never written to disk as a plain file:

     ```sh
     [ -e ~/.password-store/age/backup.key.gpg ] || age-keygen | pass insert -m age/backup.key
     ```

   - **Import a key file you already have**, for example the one for a public key that's already in your config:

     ```sh
     [ -e ~/.password-store/age/backup.key.gpg ] || pass insert -m age/backup.key < <key file>
     pass show age/backup.key | cmp - <key file> && shred -u <key file>
     ```

   > [!IMPORTANT]
   > Keep the `[ -e ... ] ||` guard. With piped input, `pass insert` overwrites an existing entry without asking, and every archive made with the old key becomes unreadable.

3. Print the public key, and copy it for [step 7](#7-write-the-configs):

   ```sh
   pass show age/backup.key | age-keygen -y
   ```

4. Copy the output of `pass show age/backup.key` into a Bitwarden secure note named `age/backup.key`. If you lose your GnuPG key, `pass` can't decrypt the entry, and this copy is the only way to read the archives.
5. If your store is [shared with git](https://github.com/1npo/encamp/blob/main/docs/guides/pass-git.md), send the entry to your remote:

   ```sh
   pass git push
   ```

> [!NOTE]
> If `globule` pulls the same `pass` store, it gets `age/backup.key` too, and anything running as you there can read it while the store is unlocked. Backups don't need it. To keep it off `globule` entirely, store it only in Bitwarden.

## 6. Set up the destinations

Each script uploads every archive to all of its destinations. A run counts as successful only when all of them succeed.

### NAS

Mount the share, then create one directory for each script. The scripts refuse to create them, so that an unmounted share is caught.

```sh
mkdir -p /mnt/net/apothiki/Backups/gmail /mnt/net/apothiki/Backups/gcal
```

### Set up rclone

[rclone](https://rclone.org/) uploads the archives to Google Drive and Dropbox. Each connection is a **remote**, stored with its sign-in token in `~/.config/rclone/rclone.conf`. Encrypt that file, because the tokens give access to your cloud storage.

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

rclone needs its own OAuth client: its shared one is being retired during 2026. This uses the project from [step 2](#2-create-the-project-and-enable-the-apis), with the Drive API enabled. Because the app is in Personal mode, the copies go to the same Google account.

1. Go to **Google Auth platform** → **Clients** → **Create client**. Choose **Desktop app**, name it `rclone`, and choose **Download JSON**. Store it as in [step 4](#4-create-the-oauth-client):

   ```sh
   pass insert -m gcp/rclone.json < ~/Downloads/client_secret_<id>.json
   pass show gcp/rclone.json | cmp - ~/Downloads/client_secret_<id>.json && shred -u ~/Downloads/client_secret_<id>.json
   ```

2. Run `rclone config`, choose `n` (**New remote**), and answer:

   | Prompt | Answer |
   |---|---|
   | `name>` | `gdrive` |
   | `Storage>` | `drive` |
   | `client_id>` | Output of `pass show gcp/rclone.json \| jq -r .installed.client_id` |
   | `client_secret>` | Output of `pass show gcp/rclone.json \| jq -r .installed.client_secret` |
   | `scope>` | `drive.file` (**Access to files created by rclone only**) |
   | Anything else | Press Enter for the default |

3. When asked about using a web browser, answer yes, and sign in with the account that created the project.

With `drive.file`, rclone sees only what this client created. Let it create the `Backups` folder itself, or you get a second folder with the same name. If you later change the client, rclone no longer sees the old archives and can't prune them.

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

Make sure each has room for `keep_last` archives from both scripts ([step 10](#10-check-on-them-and-restore)).

If a sign-in stops working, renew it with `rclone config reconnect gdrive:` (or `dropbox:`).

## 7. Write the configs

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
   | `[encryption] recipients` | The `age1...` public key from [step 5](#5-create-the-encryption-key) |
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

## 8. Sign in and run the first backups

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

   A large mailbox can hit Google's rate limit and exit with an error. Progress is saved, so run it again. To repeat until it finishes (stop with Ctrl+C if the error isn't about rate limits):

   ```sh
   until backup_gmail.py run; do sleep 60; done
   ```

> [!IMPORTANT]
> The downloaded mail in `~/.local/state/backup-gmail/` is **not** encrypted. Keep it on an encrypted disk.

## 9. Schedule the backups

Each script has a service and a timer: Gmail runs at 02:00 and Calendar at 02:30, each delayed by up to 15 minutes. With `Persistent=true`, a run missed while the machine was off starts at the next boot.

The units are part of [encamp](https://github.com/1npo/encamp), in `configs/user/systemd/.config/systemd/user/`. On `globule`, after [step 8](#8-sign-in-and-run-the-first-backups):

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

## 10. Check on them and restore

```sh
systemctl --user list-timers 'backup-g*'              # next and last run
systemctl --user --failed                             # services whose last run failed
journalctl --user -u backup-gmail.service --since -7d
ls -l /mnt/net/apothiki/Backups/gmail /mnt/net/apothiki/Backups/gcal
```

A quiet night makes no new archive: both scripts upload only when something changed.

| | Gmail | Calendar |
|---|---|---|
| Each archive holds | All mail downloaded so far, including mail since deleted from Gmail | The calendars as they were at that moment |
| Archives kept (`keep_last`) | 3 | 30, which is how far back you can undo a deletion |

### Restore

Restore on a machine other than `globule`, such as your desktop. It needs:

- `age`, uv and this repository
- your `pass` store, with `age/backup.key`
- an archive copied from the NAS, Google Drive or Dropbox (a browser download works)

It needs no Google sign-in or config. Pipe the private key from `pass` into `restore`; `--identity -` reads it from standard input, so no key file is written:

```sh
pass show age/backup.key | backup_gmail.py restore gmail-<date>-<time>.tar.gz.age ./gmail --identity -
pass show age/backup.key | backup_gcal.py restore gcal-<date>-<time>.tar.gz.age ./gcal --identity -
```

Without `pass`, save the Bitwarden copy to a file, pass its path to `--identity`, and delete the file afterwards.

Do this once after the first backup: it's the only check that your stored private key matches the public key in your configs. The restored files aren't encrypted, so delete them when you're done.

## Troubleshooting

| Message | Cause and fix |
|---|---|
| `Google sign-in failed: invalid_grant` | The sign-in expired or was revoked. Run `auth` again. Changing your Google password revokes the Gmail sign-in. If it happens weekly, the project is an External app in **Testing**, not a Personal one ([step 3](#3-configure-the-oauth-app)). |
| `client_user_mismatch` in the browser | Sign in with the account that created the project. |
| `Gmail API error 403` saying the API is disabled or not used in the project | Enable the API ([step 2](#2-create-the-project-and-enable-the-apis)), wait a few minutes, and retry. |
| `Gmail API failed 6 times` | Usually the rate limit. Run it again; progress is saved. |
| `pass show <entry>` `timed out` or `failed` in the journal | `gpg-agent` is locked. See [step 9](#9-schedule-the-backups). |
| `doesn't exist. Is the share mounted?` | Mount the NAS share, or create the destination directory. |
| `rclone copyto` `failed` | Run `rclone lsd <remote>:` in your shell. If that fails, run `rclone config reconnect <remote>:`. If it works, the service is missing `RCLONE_PASSWORD_COMMAND`. |
| `isn't the JSON file of an OAuth client` | `credentials` points at something else, or the client isn't a **Desktop app** ([step 4](#4-create-the-oauth-client)). |
| `Another backup_gmail.py run is in progress` | Wait for it, for example the first run started by hand. |

A calendar that Google refuses to share is listed in the archive's manifest, the rest are still backed up, and the run exits 1. If it's permanent, add it to `exclude`.

## Remove access

- **One machine or both scripts:** remove the app at <https://myaccount.google.com/connections>, and delete the `refresh-token` entries from `pass`.
- **A leaked client secret:** add a new secret to the client in the console, update the `pass` entry, then delete the old one.
- **rclone:** remove the app at <https://myaccount.google.com/connections> or under [Dropbox's connected apps](https://www.dropbox.com/account/connected_apps), then run `rclone config delete <remote>`.
- **Everything:** disable the timers, then delete the Google Cloud project.

  ```sh
  systemctl --user disable --now backup-gmail.timer backup-gcal.timer
  ```

  Archives already on the NAS, Google Drive and Dropbox stay where they are.
