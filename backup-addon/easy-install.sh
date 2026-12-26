#!/usr/bin/env bash
set -euo pipefail
umask 077
base=$(cd -- "$(dirname -- "$0")/.." && pwd)
check=false
case "${1:-}" in
  "") ;;
  --check-only) check=true; shift ;;
  *) echo "Usage: install.sh [--check-only]" >&2; exit 2 ;;
esac
[[ $# == 0 ]] || exit 2
[[ $(id -u) == 0 ]] || { echo "Run the installer using sudo." >&2; exit 1; }
for cmd in python3 systemctl; do command -v "$cmd" >/dev/null; done
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
python3 "$base/backup-addon/check-install.py" "$base/backup-addon/config.example.json" /etc/rebecca-backup-ava/config.json "$tmp/config.json"
if "$check"; then echo "Check-only: no service or configuration was changed."; exit 0; fi
# If installed, preserve the existing configuration, scheduler, and password.
# Do not replace code during an active backup/restore.
if systemctl is-active --quiet backup-ava-web.service; then
    python3 - <<'PY'
import base64,json,pathlib,urllib.request
p=pathlib.Path("/etc/rebecca-backup-ava/web-password").read_text().strip()
a=base64.b64encode(("admin:"+p).encode()).decode()
r=urllib.request.Request("http://127.0.0.1:54185/api/state",headers={"Authorization":"Basic "+a})
with urllib.request.urlopen(r,timeout=15) as result: state=json.load(result)
if state.get("busy"): raise SystemExit("An operation is running. Retry after it completes.")
PY
fi
# Existing config is not overwritten. New install gets preflight-generated inventory.
bash "$base/backup-addon/install-local.sh" "$tmp/config.json"
systemctl enable --now backup-ava-web.service
python3 - <<'PY'
import base64,json,pathlib,time,urllib.request
p=pathlib.Path("/etc/rebecca-backup-ava/web-password").read_text().strip()
a=base64.b64encode(("admin:"+p).encode()).decode()
for i in range(10):
    try:
        req=urllib.request.Request("http://127.0.0.1:54185/api/state",headers={"Authorization":"Basic "+a})
        with urllib.request.urlopen(req,timeout=5) as r: response=json.load(r)
        if "coverage" in response:break
    except Exception:time.sleep(1)
else:raise SystemExit("Dashboard did not respond; inspect backup-ava-web.service.")
print("Dashboard is ready on http://127.0.0.1:54185 (use SSH forwarding or authenticated HTTPS proxy).")
print("Username: admin")
print("Password file: /etc/rebecca-backup-ava/web-password (root only)")
print("Review the detected file inventory before first backup. Rebecca was not restarted.")
PY
