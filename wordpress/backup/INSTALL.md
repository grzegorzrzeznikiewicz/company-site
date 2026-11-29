# Off-host backup adapter (GSWEB-24)

`gama-wordpress-backup-adapter` is the `backup_adapter` that the production
release host calls before and during every standard release
(`wordpress/release/host_ops.py`). It also runs the daily backup and the
restore drill. Backups are encrypted restic snapshots in versioned off-host
object storage (OVH Object Storage, S3 API). restic encrypts on the host
before upload, so the storage provider never sees plaintext.

| Action | Caller | What it does |
| --- | --- | --- |
| `preflight` | release host | Proves the off-host repository is reachable and that a restore drill against this repository is fresh. |
| `verify-backup` | release host | Checks the release backup directory against the bound checksums, uploads it, reads the inventory back from the remote snapshot and returns the evidence. |
| `scheduled` | daily timer | Runs `bin/backup` on `gama-wp-production`, uploads, applies retention (`--keep-daily`/`--keep-monthly`, grouped by host), removes local staging older than `staging_keep_days`. |
| `restore-drill [snapshot]` | timer on the 1st and 15th, or operator | Downloads the snapshot, verifies SHA-256, restores it with `bin/restore` into a fresh `gama-restore-drill-*` namespace, removes only that namespace, and records `restore-drill.json`. |

Standard output carries only the JSON result; restic output goes to the
private log file. Release evidence fails closed when there is no restore drill
record, when it is older than `restore_max_age_seconds`, or when it belongs to
another repository. Run the first restore drill before the first release.

## Install (root, from a reviewed checkout, after owner approval)

```sh
apt-get install -y restic
install -d -o root -g root -m 0755 /usr/local/lib/gama-wordpress-backup
install -o root -g root -m 0644 wordpress/backup/offhost.py /usr/local/lib/gama-wordpress-backup/offhost.py
install -o root -g root -m 0755 wordpress/backup/bin/gama-wordpress-backup-adapter /usr/local/sbin/gama-wordpress-backup-adapter
install -d -o root -g root -m 0700 /etc/gama-wordpress-backup /var/lib/gama-wordpress-backup
```

The owner writes the two secret files himself (mode 0600, root):

- `/etc/gama-wordpress-backup/s3.env`: `AWS_ACCESS_KEY_ID=…`, `AWS_SECRET_ACCESS_KEY=…`,
  optional `AWS_DEFAULT_REGION=…`. No other keys are accepted.
- `/etc/gama-wordpress-backup/restic-password`: the repository password. Keep a
  copy in a password manager; without it the backups cannot be read.

`/etc/gama-wordpress-backup/adapter.json` (root, 0644, exactly these keys):

```json
{
  "restic": "/usr/bin/restic",
  "repository": "s3:https://s3.<region>.io.cloud.ovh.net/<bucket>/production",
  "password_file": "/etc/gama-wordpress-backup/restic-password",
  "credentials_file": "/etc/gama-wordpress-backup/s3.env",
  "backup_root": "<host-config backup_root>",
  "state_dir": "/var/lib/gama-wordpress-backup",
  "log_file": "/var/lib/gama-wordpress-backup/adapter.log",
  "keep_daily": 30,
  "keep_monthly": 12,
  "wordpress_root": "<host-config wordpress_root>",
  "env_file": "<host-config env_file>",
  "docker": "/usr/bin/docker",
  "staging_keep_days": 2
}
```

Then initialise the repository, run the first backup and the first drill:

```sh
env $(cat /etc/gama-wordpress-backup/s3.env) RESTIC_REPOSITORY=<repository> \
  RESTIC_PASSWORD_FILE=/etc/gama-wordpress-backup/restic-password restic init
/usr/local/sbin/gama-wordpress-backup-adapter scheduled
/usr/local/sbin/gama-wordpress-backup-adapter restore-drill
install -o root -g root -m 0644 wordpress/backup/systemd/* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now gama-wordpress-backup.timer gama-wordpress-restore-drill.timer
```

Host release configuration (`host-config.json`) gains:

| Key | Value |
| --- | --- |
| `findmnt` | `/usr/bin/findmnt` |
| `backup_root` | the staging directory, which must be its own mount point |
| `backup_source` | that mount's `findmnt -n -o SOURCE --target <backup_root>` |
| `backup_adapter` | `/usr/local/sbin/gama-wordpress-backup-adapter` |
| `restore_max_age_seconds` | `2592000` (30 days) |
| `minimum_retention_days` | `30` |

The bucket should have object versioning enabled and access logging on. An
alert when `/var/lib/gama-wordpress-backup/last-backup.json` is older than 24
hours is still a follow-up.

## Local verification

```sh
python3 -m unittest wordpress.tests.release.test_offhost_backup -v
```

The restic-backed tests run when `restic` is installed and use a temporary
local repository; production configuration refuses local repositories.
