# Rebecca Backup Ava — independent backup add-on

Development preview. This component is separate from the migration utility. It must not import users from other panels or modify the source panel during backup.

## Phase 1 acceptance criteria

- Full panel database: every table and row, including users, admins, admin permissions and ownership, current and historical usage, notes/tags, nodes, node control state, host/inbound/service configuration, subscription tokens, settings, and integration credentials. No table allowlist or row filtering.
- Persistent configuration and data roots, environment files, custom templates (including Zomorod), certificates and key material, panel installation metadata, and explicit additional referenced files. Any missing required root is a hard failure. Remote nodes' own filesystem is a separate host scope: central node records/configuration do not prove that the remote filesystem has been captured.
- User-triggered backup, configurable recurring backup and retention, checksum verification, inspection, private storage, and explicit manual restore only.
- Verify archive integrity and DB consistency before restore, take a rollback snapshot, restore while Rebecca is offline, then validate the restored content before starting it. No use of the known unsafe live SQLite import endpoint.
- Never publish archives, credentials, or personal data. No implicit uploads. Keep the backup store outside the paths being backed up.

Support for a deployment type must be demonstrated by a complete restore on an isolated test instance before claiming compatibility. Initial target: binary Rebecca with SQLite; MySQL/MariaDB and Docker require their own end-to-end validation. Core/production is outside development scope.

## Easy installation (recommended)

```bash
tmp=$(mktemp) && curl -fsSL https://raw.githubusercontent.com/soheil819/rebecca-backup-migration/v0.1.0-beta.2/install.sh -o "$tmp" && sudo bash "$tmp"
```

Append `--check-only` to the final command to verify compatibility without installing. The bootstrap downloads the pinned release and checks the published SHA-256. It preflights a running binary SQLite installation, preserves existing configuration, and enables the authenticated loopback web dashboard. Review all file roots before the first backup. Nonstandard installations require a reviewed configuration. No Rebecca restart, automatic backup schedule or public exposure is performed.

## Local installation (Linux/systemd; development preview)

From the complete add-on source checkout:

```bash
sudo bash backup-addon/install-local.sh
sudoedit /etc/rebecca-backup-ava/config.json
sudo python3 /opt/rebecca-backup-ava/backup_manager.py backup
sudo python3 /opt/rebecca-backup-ava/backup_manager.py list
```

The sample inventory is not universal. Add `/etc/rebecca` if it exists, all service drop-ins, externally located custom template/certificate/key files, dedicated proxy configuration, and any other persistent path actually used by the panel. Keep external data roots non-overlapping and the backup destination outside them. A backup may contain passwords, API keys, and private TLS keys: keep it in restricted storage and copy it only to an authorized encrypted destination. Full central-panel backup is not a disk image of every remote node.

After a verified manual backup, set the schedule (example: once per day, keep two verified snapshots):

```bash
sudo python3 /opt/rebecca-backup-ava/backup_manager.py schedule --enabled yes --interval-minutes 1440 --retention 2
sudo systemctl enable --now backup-ava.timer
```

Verify and prepare a restore without changing the original:

```bash
sudo python3 /opt/rebecca-backup-ava/backup_manager.py verify BACKUP_ID
sudo python3 /opt/rebecca-backup-ava/backup_manager.py prepare-restore BACKUP_ID /root/rebecca-restore-preview
```

Restore is a deliberate maintenance operation, never part of the timer. Stop Rebecca first, verify the destination paths and backup identity, and use the exact confirmation phrase. Do not start it again until the full restore result and rollback details have been checked. The add-on refuses to restore against an active or unknown service. Keep the previous backup when testing recovery.

Portable recovery: export a private archive and retain the displayed SHA-256 through a separate trusted channel. On a replacement host, register it only after matching that checksum. This imports the backup file into the store, not into the running panel.

```bash
sudo python3 /opt/rebecca-backup-ava/backup_manager.py export BACKUP_ID /root/rebecca-portable.rbfull
sudo python3 /opt/rebecca-backup-ava/backup_manager.py import /root/rebecca-portable.rbfull --sha256 TRUSTED_SHA256
sudo python3 /opt/rebecca-backup-ava/backup_manager.py restore-journals
```

If a restore was interrupted or must be undone, inspect `restore-journals`, stop all services that write to the captured roots, and use the explicit rollback operation. The journal and prior roots are retained; they are not pruned by the scheduled backup policy.

```bash
sudo rebecca-backup restore BACKUP_ID --confirm 'RESTORE BACKUP_ID'
sudo rebecca-backup rollback JOURNAL_ID --confirm 'ROLLBACK JOURNAL_ID'
```

Manual backups are never automatically pruned. Retention applies to successful scheduled backups only.

## Web dashboard (preferred administration interface)

The add-on includes an independent web service. The command-line is an optional troubleshooting interface only. Install or update with `sudo bash backup-addon/install-local.sh`, then `sudo systemctl enable --now backup-ava-web.service`. The dashboard binds only to localhost on port 54185. Use an authenticated SSH tunnel to reach it, or a separately configured authenticated TLS reverse proxy. Do not bind the plain HTTP service to a public address: the archives contain sensitive database and server secrets. Login is `admin` with the unique randomly generated password stored with mode 0600 at `/etc/rebecca-backup-ava/web-password`.

The dashboard provides backup now, recurring schedule and retention, checksum validation, archive download and upload, restore confirmation, and recovery journals. A restore stops the configured Rebecca service and dependent services, creates a verified safety copy, applies the archive offline, verifies the result, and restarts the previous services. Failed or interrupted replacements retain the recovery journals; the independent backup web service remains reachable. If recovery is uncertain it does not restart the panel automatically. All network and file roots are configured by the administrator, not arbitrary browser inputs.
