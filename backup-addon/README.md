# Rebecca Backup Ava — independent backup add-on

Development preview. This component is separate from the migration utility. It must not import users from other panels or modify the source panel during backup.

## Phase 1 acceptance criteria

- Full panel database: every table and row, including users, admins, admin permissions and ownership, current and historical usage, notes/tags, nodes, node control state, host/inbound/service configuration, subscription tokens, settings, and integration credentials. No table allowlist or row filtering.
- Persistent configuration and data roots, environment files, custom templates (including Zomorod), certificates and key material, panel installation metadata, and explicit additional referenced files. Any missing required root is a hard failure. Remote nodes' own filesystem is a separate host scope: central node records/configuration do not prove that the remote filesystem has been captured.
- User-triggered backup, configurable recurring backup and retention, checksum verification, inspection, private storage, and explicit manual restore only.
- Verify archive integrity and DB consistency before restore, take a rollback snapshot, restore while Rebecca is offline, then validate the restored content before starting it. No use of the known unsafe live SQLite import endpoint.
- Never publish archives, credentials, or personal data. No implicit uploads. Keep the backup store outside the paths being backed up.

Support for a deployment type must be demonstrated by a complete restore on an isolated test instance before claiming compatibility. Verified targets: binary Rebecca with SQLite and local MySQL 8.4 (dedicated InnoDB application schema, primary-key tables). Remote MySQL, MariaDB and Docker are unverified. Core/production is outside development scope.

## Easy installation (recommended)

```bash
tmp=$(mktemp) && curl -fsSL https://raw.githubusercontent.com/soheil819/rebecca-backup-migration/v0.1.0-beta.3/install.sh -o "$tmp" && sudo bash "$tmp"
```

Append `--check-only` to the final command to verify compatibility without installing. The bootstrap downloads the pinned release and checks the published SHA-256. It preflights a running binary SQLite or local MySQL 8.4 installation, preserves existing configuration, and enables the authenticated loopback web dashboard. Review all file roots before the first backup. Nonstandard installations or a switched database engine require a reviewed configuration. For MySQL see the example below. No Rebecca restart, automatic backup schedule or public exposure is performed during installation.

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


## MySQL 8.4 (binary/systemd, local server)

MySQL backup is a logical consistent `mysqldump --single-transaction` of the **entire dedicated Rebecca application schema** with all InnoDB tables, full records, primary keys, indexes, foreign keys, credentials and usage records. The dump is reimported using a disposable account restricted to a generated staging schema; data statement digests, row counts, table schema and foreign keys are compared. A failure prevents archive publication. Active MySQL raw data directories and system databases are never copied. This beta refuses views, triggers, stored routines, events, external foreign keys, non-InnoDB and non-primary-key tables rather than producing an incomplete snapshot.

On a standard server the easy installer detects SQLite/MySQL from Rebecca's local env file. MySQL needs the MySQL 8.4 server and matching `mysql` / `mysqldump` command line utilities. The root Unix-socket login must be permitted; if your setup requires a different administrative credential, provide the absolute `mysql_admin_option_file` path to a root-owned 0600 client option file (no credentials in the dashboard or command line). The administrator requires privileges to create/drop isolated schemas/users and atomically rename tables; the application account is used only for the application snapshot.

Example: copy and review [config.mysql.example.json](config.mysql.example.json). Set `database_backend` to `mysql`, and `database` to Rebecca's schema name (not a URL). The application account is read from the explicit `env_file`, the archive contains that env file, and the configured roots must include all active files (including service drop-ins and proxy settings if applicable). Do not include the MySQL data directory, system schemas or backup store inside a captured root. If switching engines on an existing installation, keep the old config and archives and edit the config explicitly; the installer does not overwrite the old config. Other-engine archive restore buttons are disabled.

MySQL full restore verifies the archive checksum, stops the configured Rebecca services (not MySQL), creates a safety backup and imports into a restricted temporary schema to check every table/row digest before switching. It will refuse the switch if database connections remain. The service files are staged with matching metadata and the tables move in one atomic `RENAME TABLE` statement: current tables go into a retained rollback schema, archived tables enter the destination schema. A durable journal coordinates file-root replacement and table recovery even if interrupted. Explicit rollback keeps the replaced tables in a separate rejected schema; neither rollback schema nor previous root copies are subject to scheduled pruning. Do not use manual SQL while a recovery is in progress. A successfully verified rollback can be followed by the normal web restart workflow.

The current restore contract requires the same dedicated schema name, charset/collation, declared paths and matching application DB credentials as the archive. On a replacement host, provision the matching MySQL account and schema first; the MySQL server's system accounts and grants are outside the panel's logical backup. Remote-node filesystem contents, undelivered traffic and server-wide MySQL configuration are outside this scope. Cross-engine migration is a separate feature, not a MySQL restore operation.

Tested on MySQL 8.4.13: full backup, restricted reimport, offline restore and reverse atomic swap with a real Rebecca schema; test rows included Unicode, JSON, binary payloads, and a foreign-key relationship. File replacement/rollback and panel restart were validated. No production server was changed.
