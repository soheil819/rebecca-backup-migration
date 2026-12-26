#!/usr/bin/env bash
set -euo pipefail
umask 077
if [[ $(id -u) != 0 ]]; then echo 'Run using sudo on the Rebecca server.' >&2; exit 1; fi
command -v python3 >/dev/null
command -v systemctl >/dev/null
base=$(cd -- "$(dirname -- "$0")/.." && pwd)
# Install only original add-on files; never touch Rebecca files, service, or database.
for f in backup.py backup_mysql.py backup_manager.py backup_web.py backup-web.html backup-addon/config.example.json backup-addon/backup-ava.service backup-addon/backup-ava.timer backup-addon/backup-ava-web.service backup-addon/fonts/Vazirmatn.woff2 backup-addon/fonts/Vazirmatn-OFL.txt; do
  [[ -f "$base/$f" && ! -L "$base/$f" ]] || { echo "Missing required add-on file: $f" >&2; exit 1; }
done
install -d -m 0700 /opt/rebecca-backup-ava /etc/rebecca-backup-ava /var/backups/rebecca-ava
install -m 0600 "$base/backup.py" /opt/rebecca-backup-ava/backup.py
install -m 0600 "$base/backup_mysql.py" /opt/rebecca-backup-ava/backup_mysql.py
install -m 0700 "$base/backup_manager.py" /opt/rebecca-backup-ava/backup_manager.py
install -m 0700 "$base/backup_web.py" /opt/rebecca-backup-ava/backup_web.py
install -m 0600 "$base/backup-web.html" /opt/rebecca-backup-ava/backup-web.html
install -d -m 0700 /opt/rebecca-backup-ava/fonts
install -m 0600 "$base/backup-addon/fonts/Vazirmatn.woff2" /opt/rebecca-backup-ava/fonts/Vazirmatn.woff2
install -m 0600 "$base/backup-addon/fonts/Vazirmatn-OFL.txt" /opt/rebecca-backup-ava/fonts/Vazirmatn-OFL.txt
if [[ ! -e /etc/rebecca-backup-ava/web-password ]]; then
  python3 -c 'import os,secrets; fd=os.open("/etc/rebecca-backup-ava/web-password",os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600); os.write(fd,(secrets.token_urlsafe(32)+"\n").encode()); os.close(fd)'
fi
if [[ ! -e /etc/rebecca-backup-ava/config.json ]]; then
  install -m 0600 "${1:-$base/backup-addon/config.example.json}" /etc/rebecca-backup-ava/config.json
fi
install -m 0644 "$base/backup-addon/backup-ava.service" /etc/systemd/system/backup-ava.service
install -m 0644 "$base/backup-addon/backup-ava.timer" /etc/systemd/system/backup-ava.timer
if [[ -e /usr/local/sbin/rebecca-backup && ! -f /usr/local/sbin/rebecca-backup ]]; then
  echo 'Existing command is not a regular file; not replacing.' >&2; exit 1
fi
launcher=$(mktemp)
trap 'rm -f -- "$launcher"' EXIT
cat > "$launcher" <<'LAUNCHER'
#!/bin/sh
exec /usr/bin/python3 /opt/rebecca-backup-ava/backup_manager.py "$@"
LAUNCHER
install -m 0755 "$launcher" /usr/local/sbin/rebecca-backup
install -m 0644 "$base/backup-addon/backup-ava-web.service" /etc/systemd/system/backup-ava-web.service
systemctl daemon-reload
cat <<'TEXT'
Rebecca Backup Ava installed. No backup schedule or restore started. Web service is ready to enable on loopback.
Review /etc/rebecca-backup-ava/config.json and confirm ALL persistent paths.
Run: sudo rebecca-backup --help
Enable the web dashboard with: sudo systemctl enable --now backup-ava-web.service
Open through SSH forwarding: ssh -L 54185:127.0.0.1:54185 USER@SERVER
Visit http://127.0.0.1:54185 and sign in as admin using the protected web-password file.
The full backup contains sensitive secrets: never expose this HTTP port directly to the internet.
TEXT
