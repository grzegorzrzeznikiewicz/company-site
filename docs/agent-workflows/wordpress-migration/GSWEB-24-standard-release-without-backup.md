# GSWEB-24 — standard releases without a data backup

Owner decision, 2026-11-29: standard production releases may run without an
off-host data backup until a backup target is set up. Without this switch the
host preflight in `wordpress/release/host_ops.py` refuses every standard
release that lacks the six backup keys and a backup adapter.

The switch is one entry in the root-owned host configuration
(`/srv/gama-wordpress-production/control/host-config.json`), and nothing else
is accepted as its value:

```json
"standard_release_without_backup": {"accept_data_loss_without_backup": true}
```

With it, preflight returns a waiver bound to the exact release (operation ID,
Git SHA, image, `scope: standard`). The transaction records that waiver as
`backup_waiver` in `operation.json` and skips the backup step. Every other
check is unchanged: mode, source verification, health, deploy, verification,
and automatic code recovery to the previous image with the current database
and uploads.

Risk accepted by the owner: if a release corrupts the database or uploads,
there is no copy to restore from. Code recovery still works because it never
needed a backup.

To require backups again, remove the entry and configure the backup adapter
(`wordpress/backup/INSTALL.md`, PR #19). A first cutover still needs its own
`first_cutover_without_backup` record; this switch does not apply to it.
