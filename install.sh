#!/usr/bin/env bash
# Standalone verified release installer. Download this script, inspect, then sudo bash.
set -euo pipefail
umask 077
version=v0.1.0-beta.3
repo=https://github.com/soheil819/rebecca-backup-migration
archive=rebecca-backup-migration-${version}.tar.gz
[[ $(id -u) == 0 ]] || { echo "Run using sudo bash." >&2; exit 1; }
for cmd in curl python3 bash; do command -v "$cmd" >/dev/null; done
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
base="$repo/releases/download/$version"
curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --retry 2 --max-time 120 "$base/SHA256SUMS" -o "$tmp/SHA256SUMS"
curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --retry 2 --max-time 120 "$base/$archive" -o "$tmp/$archive"
python3 - "$tmp" "$archive" <<'PY'
import hashlib, pathlib, re, sys, tarfile
p=pathlib.Path(sys.argv[1]);name=sys.argv[2];a=p/name
if a.stat().st_size>10*1024*1024:raise SystemExit("Unexpected release archive size")
entries=[line.split() for line in (p/"SHA256SUMS").read_text().splitlines()]
expected=[fields[0] for fields in entries if len(fields)==2 and fields[1]==name and re.fullmatch(r"[a-f0-9]{64}",fields[0])]
if len(expected)!=1 or hashlib.sha256(a.read_bytes()).hexdigest()!=expected[0]:
    raise SystemExit("Release checksum mismatch")
prefix=name.removesuffix(".tar.gz")
with tarfile.open(a,"r:gz") as t:
    total=0; members=t.getmembers()
    if len(members)>256:raise SystemExit("Unexpected archive member count")
    for m in members:
        q=pathlib.PurePosixPath(m.name)
        if q.is_absolute() or ".." in q.parts or q.parts[0]!=prefix or not (m.isfile() or m.isdir()):
            raise SystemExit("Unsafe archive member")
        total+=m.size
        if total>20*1024*1024:raise SystemExit("Unexpected uncompressed archive size")
    t.extractall(p)
print("Release checksum verified.")
PY
bash "$tmp/rebecca-backup-migration-$version/backup-addon/easy-install.sh" "$@"
