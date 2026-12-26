# Rebecca Backup & Migration

**v0.1.0-beta.1 — Backup and restore beta**

Independent, self-hosted web dashboard for Rebecca panel backups and disaster recovery. Migration from PasarGuard and Sanaei (3x-ui) is planned for a separate phase and is not included in this release.

## What works in this beta

- Full consistent SQLite snapshots of every table, including users, admins, permissions, usage and traffic history, node records, subscriptions and settings.
- Explicit inventory of persistent local files: configuration, templates, certificates, keys and installation metadata.
- Manual and scheduled backups, scheduled retention, checksum verification, download and upload.
- Offline restore with a verified safety copy, explicit confirmation and rollback journal.
- Authenticated web dashboard, Persian RTL interface, offline Vazirmatn font and light/dark themes.

Tested on an isolated Linux/systemd binary Rebecca installation using SQLite. The real backup/restore round-trip retained database records and inventoried files, and the panel restarted successfully. Remote node filesystems and traffic not yet delivered to the central panel are outside the central backup. Docker and MySQL/MariaDB are **not verified for full restore**.

## Installation

For a supported Linux/systemd server with Python 3 and an existing Rebecca installation:

```bash
git clone --branch v0.1.0-beta.1 --depth 1 https://github.com/soheil819/rebecca-backup-migration.git
cd rebecca-backup-migration
sudo bash backup-addon/install-local.sh
```

Review `/etc/rebecca-backup-ava/config.json` before using the add-on. Match every persistent path and service to the actual Rebecca installation. The sample is not a universal configuration.

```bash
sudo systemctl enable --now backup-ava-web.service
```

The independent web interface listens on the server's loopback at port 54185. Access through an SSH tunnel or an authenticated HTTPS reverse proxy. The username is `admin`; the generated password is stored in the root-only `/etc/rebecca-backup-ava/web-password` file. Never publish this password or expose the plain HTTP service to the internet.

See [the full backup and restore guide](backup-addon/README.md) for scheduling, inventory, archive verification, portable recovery and rollback instructions.

## Testing

```bash
python3 -m unittest discover -s tests -v
```

**Beta:** verify an independent backup and restore on a separate test instance before relying on this release for production data. Backups contain sensitive data and credentials. Store and transfer them securely.

## Roadmap

- [x] Independent backup and restore web dashboard for binary SQLite Rebecca
- [ ] End-to-end restore compatibility for other deployment/database types
- [ ] Migration from PasarGuard and Sanaei (3x-ui), with verified ownership, traffic, credentials and legacy subscription compatibility

## فارسی

افزونهٔ مستقل بکاپ و بازیابی کامل ربکا، با پنل تحت وب، بکاپ زمان‌بندی‌شده، بررسی سلامت آرشیو و ریستور امن. این نسخهٔ بتا مخصوص نصب باینری ربکا با SQLite است. بخش مهاجرت از پاسارگارد و ثنایی هنوز منتشر نشده است.

[راهنمای نصب و بازیابی](backup-addon/README.md)
