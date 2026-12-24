# Hetzner Storage Box for restic backups

This guide takes you from no Hetzner account to a Storage Box that [`backup_nas.py`](../scripts/backup_nas.py) backs up to every night. At the end you have:

- a Hetzner account protected by 2FA
- a Storage Box with automatic snapshots that a stolen SSH key can't delete
- a sub-account that can only see its own `restic` directory, reachable over SFTP with a dedicated key
- an initialized, encrypted restic repository on it

Hetzner details were checked against [docs.hetzner.com](https://docs.hetzner.com/storage/storage-box/) and the [product page](https://www.hetzner.com/storage/storage-box/) on 2026-12-02. Hetzner changes its console and prices from time to time, so trust the console over this page where they differ.

## Costs

| Tier | Capacity | Monthly price (excl. VAT) | Snapshot slots (manual + automatic) |
|---|---|---|---|
| BX11 | 1 TB | €3.20 | 10 + 10 |
| BX21 | 5 TB | €10.90 | 20 + 20 |
| BX31 | 10 TB | €20.80 | 30 + 30 |
| BX41 | 20 TB | €40.60 | 40 + 40 |

- Billing is hourly until it reaches the monthly price, then it stops at that price. You're billed at the end of the month.
- There's no minimum term, and cancellation takes effect immediately.
- Traffic is unlimited, so restores and `restic check --read-data-subset` cost nothing extra.
- You can change tiers later. A move to a smaller tier only works if your data fits it.
- Confirm the setup fee and your VAT rate at checkout.

## 1. Create a Hetzner account

1. Open <https://accounts.hetzner.com/login> and choose **Register Now**.
2. Enter your email address, your contact details and a billing address. Turn off any VPN and use a non-free email address, as Hetzner advises; both reduce the chance of the account being flagged.
3. Click the confirmation link Hetzner emails you, then log in.
4. Add a payment method under billing. Hetzner accepts:
   - VISA, Mastercard, AMEX and UnionPay cards
   - SEPA direct debit (EUR accounts only)
   - bank transfer, with your customer ID as the reference
   - PayPal, which you pay manually

   Apple Pay and similar wallets aren't accepted.
5. Be ready for identity verification. Hetzner may ask for it before processing your first order. You can verify in either of two ways:
   - upload a government ID card or passport
   - make an advance payment from your own credit card. Unused credit is refundable.

   If verification stalls, contact `cda-review@hetzner.com`.

### Turn on 2FA

Anyone who gets into this account can delete the Storage Box and its snapshots, so 2FA is not optional here.

1. In [Hetzner Accounts](https://accounts.hetzner.com/), open **Settings** → **Two-factor authentication** → **Enable 2-FA**.
2. Enter your password, and save the **recovery key** in `pass` and Bitwarden:

   ```sh
   pass insert hetzner/2fa-recovery-key
   ```

3. Choose a method and finish enrolling. You can add more than one.

## 2. Order the Storage Box

Stand-alone Storage Boxes are ordered and managed only in the [Hetzner Console](https://console.hetzner.com/). Robot no longer handles them.

1. In the console, create or open a project, then go to **Storage Boxes** → **Create Storage Box**.
2. Fill in the form:

   | Field | Value |
   |---|---|
   | Location | Germany or Finland. Either works; pick the one with the lower latency from home. |
   | Type | **BX21** (5 TB) |
   | SSH key | Leave empty. The backup key goes on the sub-account, in step 4. |
   | Password | Leave empty to have one generated, then copy it straight away. It can't be shown again. |
   | SSH Support | **On** (this opens port 23) |
   | External Reachability | **On** (required to connect from outside Hetzner's network) |
   | Other protocols (Samba, WebDAV) | Off |
   | Name | `backup-nas` |

3. Choose **Create & Buy now**.
4. Store the main account's details:

   ```sh
   pass insert hetzner/storage-box/username   # uXXXXX
   pass insert hetzner/storage-box/password
   ```

The box's address is `uXXXXX.your-storagebox.de`. Always use that hostname, not its IP addresses, which can change. Port 23 can take a few minutes to start answering after SSH Support is enabled.

### Ports

| Port | Service | Key format in `.ssh/authorized_keys` |
|---|---|---|
| 22 | SFTP and SCP only. Always on. | RFC4716 |
| 23 | SFTP, rsync, Borg, and a limited shell (`ls`, `du`, `df`, `mkdir`, `rm`, …) | OpenSSH |

This guide uses port 23 throughout. `install-ssh-key` (step 4) writes both key formats, so port 22 also works with the same key.

## 3. Turn on automatic snapshots

Snapshots are taken by Hetzner. They're read-only to you and can't be deleted over SSH, so they let you recover even if someone uses your backup key to wipe the repository. They're free, but they use the box's capacity: only data changed or deleted since the snapshot takes extra space.

1. In the console, open the Storage Box → **Snapshots** → **Enable automatic snapshots**.
2. Set it to **weekly**, at a time outside the nightly backup (for example Wednesday 12:00), with **2** slots. When the slots are full, Hetzner deletes the oldest automatic snapshot. Manual snapshots are never deleted automatically.

To look inside snapshots, turn on **Display snapshot directory**. They then appear read-only under `/.zfs/snapshot`, or `/home/.zfs/snapshot` over port 23.

Restoring with **Rollback** reverts the whole box to that snapshot. It deletes everything newer, including newer snapshots. To restore without losing anything newer, copy the repository out of `.zfs/snapshot/<name>/` instead.

## 4. Create the backup sub-account

The backup job logs in as a sub-account that can only see its own directory. A leaked key then exposes nothing but encrypted restic data, and never your main login.

1. In the console, open the Storage Box → **Sub-accounts** → create one with:

   | Field | Value |
   |---|---|
   | Directory | `backup-nas` |
   | Read-only | Off (restic needs to write) |
   | SSH Support | **On** |
   | External Reachability | **On** |
   | Samba, WebDAV | Off |
   | Password | Generated. Copy it now. |

2. Note the sub-account's username. It looks like `uXXXXX-sub1`, and its host is `uXXXXX-sub1.your-storagebox.de`.
3. Store its details:

   ```sh
   pass insert hetzner/storage-box/backup-nas/username   # uXXXXX-sub1
   pass insert hetzner/storage-box/backup-nas/password
   ```

Sub-accounts share the box's 5 TB. If you ever delete this sub-account, you must delete it before its directory can be removed.

## 5. Create and install the SSH key

Run these on the machine that runs the backups (`globule`).

1. Create a dedicated key with no passphrase. The backup job runs unattended, and the key only reaches encrypted data in one directory.

   ```sh
   ssh-keygen -t ed25519 -f ~/.ssh/id_hetzner_backup -N '' -C backup-nas@globule
   ```

2. Install it on the sub-account. This asks for the sub-account's password once:

   ```sh
   cat ~/.ssh/id_hetzner_backup.pub \
     | ssh -p 23 uXXXXX-sub1@uXXXXX-sub1.your-storagebox.de install-ssh-key
   ```

   `install-ssh-key` adds the key without overwriting existing ones. `ssh-copy-id` and `scp` replace the whole `authorized_keys` file instead.

3. Add a host alias to `~/.ssh/config`. restic and `backup_nas.py` use this alias, so the port and key never appear in the repository URL:

   ```text
   Host backup-nas-hetzner
       HostName uXXXXX-sub1.your-storagebox.de
       User uXXXXX-sub1
       Port 23
       IdentityFile ~/.ssh/id_hetzner_backup
       IdentitiesOnly yes
   ```

4. Load the key into ssh-agent. Repeat this after every reboot of `globule`. `backup_nas.py` checks for the key and emails you this command if it's missing.

   ```sh
   ssh-add ~/.ssh/id_hetzner_backup
   ```

5. Test the login with a password prompt ruled out:

   ```sh
   ssh -o BatchMode=yes backup-nas-hetzner ls
   ```

   This prints the directory listing (empty for a new sub-account) and exits. If the host key prompt appears, accept it once.

## 6. Create the restic repository

1. Put the repository location and the backup secrets in `pass`. The repository path is **relative** (`restic`, with no leading slash), because only the sub-account's home directory is writable.

   ```sh
   pass insert backup-nas/hetzner/repository   # sftp:backup-nas-hetzner:restic
   pass insert backup-nas/restic-password      # long random passphrase
   pass insert backup-nas/email/from
   pass insert backup-nas/email/to
   ```

   Without the restic password, the backups can never be decrypted, and Hetzner can't help. Keep copies in `pass` and Bitwarden on more than one machine.

2. Write the config, if encamp hasn't already stowed it:

   ```sh
   mkdir -p ~/.config/backup-nas
   backup_nas.py example-config > ~/.config/backup-nas/config.toml
   ```

   Set `[source] path` to the NAS share, and keep the `hetzner` repo block that points at `pass:backup-nas/hetzner/repository` and `~/.ssh/id_hetzner_backup`.

3. Create the repository. This is safe to run again: it skips repositories that already exist.

   ```sh
   backup_nas.py init
   ```

4. Rehearse a backup without writing anything:

   ```sh
   backup_nas.py run --dry-run
   ```

5. Start the first upload. At about 40 Mbps, 2 TB takes roughly 5 days. If it's interrupted, run it again: chunks already uploaded aren't sent twice.

   ```sh
   backup_nas.py run
   ```

   After that, the systemd timer runs it every night. Setup steps for the NAS side (the read-only mount and the sentinel file) are in the [`backup_nas.py`](../scripts/backup_nas.py) docstring.

## 7. Check on it and restore

```sh
backup_nas.py status                               # last snapshot, sizes, last prune and check
backup_nas.py restic hetzner snapshots             # every snapshot
backup_nas.py restic hetzner ls latest             # files in the newest snapshot
backup_nas.py restic hetzner restore latest --target /tmp/restore --include /mnt/net/apothiki/media/Photos
```

`status` shows the repository's size and, separately, how much of the box is used, as reported by `df` on the box. To run that yourself:

```sh
ssh backup-nas-hetzner df
```

Snapshots also take up space on the box. Hetzner Console shows the most reliable usage figure.

### From a new machine

If `globule` is gone, you need only the restic password and access to your Hetzner account:

1. Install restic.
2. Recreate the key, and install it on the sub-account as in [step 5](#5-create-and-install-the-ssh-key) (the sub-account password is in `pass`).
3. Run restic directly:

```sh
export RESTIC_REPOSITORY=sftp:backup-nas-hetzner:restic
export RESTIC_PASSWORD="$(pass backup-nas/restic-password)"
restic snapshots
restic restore latest --target ~/restore
```

## 8. Change tier or cancel

- **Upgrade** (for example to BX31 when you approach 5 TB): Storage Box → change the type in the console. Then raise `warn_tb` and `alert_tb` in `config.toml` to match.
- **Cancel:** Storage Box → **Delete**. Deletion is immediate and permanent, and it takes the snapshots with it. Restore anything you need first.

## Limits and gotchas

- Each Storage Box allows 10 concurrent connections, and up to 100 sub-accounts.
- Port 23's shell has no pipes or redirects. Only the commands Hetzner lists are available.
- Don't remove the execute permission from the sub-account's home directory, or logins fail.
- Password login can't be disabled. Keep the generated passwords long and in `pass`.
- Hetzner snapshots count against the 5 TB, so the box fills slightly faster than restic's numbers suggest.
