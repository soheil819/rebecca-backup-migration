#!/usr/bin/env python3
"""Read-only preflight for the known binary SQLite Rebecca installation."""
import json, os, re, shlex, sqlite3, subprocess, sys
from pathlib import Path
from urllib.parse import unquote
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from backup import LocalFullProvider, CORE_TABLES, _check_env, _check_service_units, _check_db_refs, _check_path_coverage, _sqlite_info, BackupError
from backup_manager import load_config, ConfigurationError

def prop(unit, key):
    p=subprocess.run(["systemctl","show",unit,"-p",key,"--value"],check=True,capture_output=True,text=True,timeout=15)
    return p.stdout.strip()

def env_database(env_path, pid):
    value=None
    for line in Path(env_path).read_text().splitlines():
        m=re.match(r"^\s*(?:export\s+)?SQLALCHEMY_DATABASE_URL\s*=\s*(.*?)\s*$",line)
        if m:
            tokens=shlex.split(m[1],comments=True)
            if len(tokens)!=1: raise ConfigurationError("Ambiguous database URL.")
            value=tokens[0]
    if pid and pid!="0":
        for item in Path("/proc",pid,"environ").read_bytes().split(b"\0"):
            if item.startswith(b"SQLALCHEMY_DATABASE_URL="):
                value=item.split(b"=",1)[1].decode()
    if not value or not value.startswith("sqlite:////") or "?" in value or "#" in value:
        raise ConfigurationError("Only explicit absolute SQLite databases are supported.")
    return Path(unquote(value[len("sqlite:///"):])).resolve()

def verify(cfg):
    unit=cfg["service"]
    if prop(unit,"LoadState")!="loaded":raise ConfigurationError("Rebecca systemd service is not loaded.")
    if prop(unit,"ActiveState")!="active":raise ConfigurationError("Start Rebecca before running the preflight.")
    p=LocalFullProvider(cfg["database"],cfg["roots"],set(cfg["required_roots"]),env_file=cfg.get("env_file"),required_paths=cfg.get("required_paths",[]))
    if not p.env or env_database(p.env,prop(unit,"MainPID"))!=p.database:
        raise ConfigurationError("Configured database does not match Rebecca's SQLite database.")
    _check_env(p.env,p.roots,p.base); _check_service_units(p.roots,p.base)
    for path in p.required_paths:_check_path_coverage(path,p.roots,p.base)
    fragment=prop(unit,"FragmentPath")
    if not fragment:raise ConfigurationError("Rebecca service file not found.")
    _check_path_coverage(fragment,p.roots,p.base)
    for path in shlex.split(prop(unit,"DropInPaths")):_check_path_coverage(path,p.roots,p.base)
    for dependent in cfg.get("dependent_services",[]):
        if prop(dependent,"LoadState")!="loaded":raise ConfigurationError("A configured dependent service is not loaded.")
        location=prop(dependent,"FragmentPath")
        if not location:raise ConfigurationError("Dependent service file not found.")
        _check_path_coverage(location,p.roots,p.base)
    _sqlite_info(p.database,CORE_TABLES)
    _check_db_refs(p.database,p.roots,p.base)

def candidate(source, installed, dest):
    if installed.exists() or installed.is_symlink():
        cfg=load_config(installed)
        mode="existing configuration (preserved)"
    else:
        cfg=json.loads(source.read_text())
        if prop(cfg["service"],"WorkingDirectory")!="/opt/rebecca" or prop(cfg["service"],"FragmentPath")!="/etc/systemd/system/rebecca.service":
            raise ConfigurationError("Nonstandard layout: supply a reviewed config.json before installing.")
        for label,path in (("etc-rebecca","/etc/rebecca"),("service-dropins","/etc/systemd/system/rebecca.service.d")):
            if Path(path).exists():cfg["roots"][label]=path
        cfg["required_roots"]=sorted(cfg["roots"])
        mode="standard binary SQLite configuration (review all persistent paths)"
    verify(cfg)
    # This file is created inside a caller-owned mode-0700 temporary directory.
    fd=os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w") as f:json.dump(cfg,f,indent=2);f.write("\n")
    print("Preflight passed:",mode)

if __name__=="__main__":
    try:
        candidate(Path(sys.argv[1]),Path(sys.argv[2]),Path(sys.argv[3]))
    except (BackupError,ConfigurationError,OSError,ValueError,sqlite3.Error,subprocess.SubprocessError) as e:
        # Never echo dotenv contents, SQL URLs or credentials.
        print("Preflight failed. Verify the supported binary SQLite deployment and all required file roots.",file=sys.stderr)
        if isinstance(e,(BackupError,ConfigurationError)):print(str(e),file=sys.stderr)
        sys.exit(1)
