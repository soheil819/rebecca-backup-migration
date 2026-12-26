#!/usr/bin/env python3
"""Standalone administrator CLI for the Rebecca full-backup add-on."""
import argparse
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path


class ConfigurationError(ValueError):
    pass


def load_config(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ConfigurationError('A regular configuration file is required')
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ConfigurationError('Configuration must have mode 0600 or stricter')
    cfg = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(cfg, dict) or cfg.get('deployment') != 'binary':
        raise ConfigurationError('Only binary/systemd Rebecca deployments are supported')
    backend=cfg.get("database_backend","sqlite")
    if backend not in ("sqlite","mysql"):
        raise ConfigurationError("Only SQLite or local MySQL 8.4 is supported")
    if not isinstance(cfg.get("store"),str) or not Path(cfg["store"]).is_absolute():
        raise ConfigurationError("store must be an absolute path")
    if backend=="sqlite":
        if not isinstance(cfg.get("database"),str) or not Path(cfg["database"]).is_absolute():
            raise ConfigurationError("database must be an absolute SQLite path")
    else:
        if not isinstance(cfg.get("database"),str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}",cfg["database"]):
            raise ConfigurationError("database must be the dedicated MySQL schema name")
        if not cfg.get("env_file"):
            raise ConfigurationError("MySQL requires the explicit Rebecca env file")
        for key in ("mysql_admin_option_file","mysql_socket"):
            if cfg.get(key) is not None and (not isinstance(cfg[key],str) or not Path(cfg[key]).is_absolute()):
                raise ConfigurationError(f"{key} must be an absolute path")
    roots = cfg.get('roots')
    required = cfg.get('required_roots')
    if not isinstance(roots, dict) or not roots or not isinstance(required, list) or set(required) != set(roots):
        raise ConfigurationError('Every declared persistent root must be required')
    for name, value in roots.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(value, str) or not Path(value).is_absolute():
            raise ConfigurationError('Root names and paths must be explicit')
        root = Path(value).resolve()
        store = Path(cfg['store']).resolve()
        if store == root or root in store.parents or store in root.parents:
            raise ConfigurationError('Backup storage must not overlap any source root')
        if root == Path('/'):
            raise ConfigurationError('Root filesystem backups are not supported')
    env_file=cfg.get('env_file')
    if env_file is not None and (not isinstance(env_file,str) or not Path(env_file).is_absolute()):
        raise ConfigurationError('env_file must be an absolute path')
    required_paths=cfg.get('required_paths',[])
    if not isinstance(required_paths,list) or any(not isinstance(path,str) or not Path(path).is_absolute() for path in required_paths):
        raise ConfigurationError('required_paths must be absolute paths')
    service = cfg.get('service', '')
    dependencies=cfg.get('dependent_services',[])
    if not isinstance(dependencies,list) or any(not isinstance(unit,str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.service', unit) for unit in dependencies):
        raise ConfigurationError('Invalid dependent service units')
    if not isinstance(service,str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.service', service):
        raise ConfigurationError('Expected an explicit systemd service unit')
    if cfg.get('remote_node_state') != 'central-only':
        raise ConfigurationError('Remote node filesystem backup is not yet supported')
    return cfg


def known_service_stopped(service):
    result = subprocess.run(['systemctl', 'show', '-p', 'LoadState', '-p', 'ActiveState', service], capture_output=True, text=True, timeout=15, check=False)
    return result.returncode == 0 and 'LoadState=loaded' in result.stdout.splitlines() and 'ActiveState=inactive' in result.stdout.splitlines()


def all_services_stopped(cfg):
    return all(known_service_stopped(unit) for unit in [cfg['service'], *cfg.get('dependent_services',[])])


def backend(cfg):
    return cfg.get("database_backend","sqlite")

def make_provider(cfg):
    if backend(cfg)=="mysql":
        from backup_mysql import MySQLFullProvider
        return MySQLFullProvider(cfg)
    from backup import LocalFullProvider
    return LocalFullProvider(Path(cfg["database"]),cfg["roots"],set(cfg["required_roots"]),deployment=cfg["deployment"],remote_node_state=cfg["remote_node_state"],env_file=cfg.get("env_file"),required_paths=cfg.get("required_paths",[]))

def verify_archive(store,cfg,backup_id):
    if backend(cfg)=="mysql":
        from backup_mysql import verify_mysql
        return verify_mysql(store,cfg,backup_id)
    return store.verify(backup_id)

def restore_archive(store,cfg,backup_id,confirm,quiesced=None):
    quiesced=quiesced or (lambda:all_services_stopped(cfg))
    if backend(cfg)=="mysql":
        from backup_mysql import restore_mysql
        return restore_mysql(store,cfg,backup_id,confirm,quiesced)
    return store.restore_full_offline(backup_id,Path(cfg["database"]),cfg["roots"],confirm,quiesced)

def rollback_archive(store,cfg,journal_id,confirm,quiesced=None):
    quiesced=quiesced or (lambda:all_services_stopped(cfg))
    if backend(cfg)=="mysql":
        from backup_mysql import recover_mysql
        return recover_mysql(store,cfg,journal_id,confirm,quiesced)
    return store.recover_restore(journal_id,confirm,quiesced)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', default='/etc/rebecca-backup-ava/config.json')
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('list', help='List available backup snapshots')
    sub.add_parser('backup', help='Create and verify a full backup now')
    sub.add_parser('tick', help='Run a scheduled backup if due')
    sub.add_parser('status', help='Show scheduled backup status')
    schedule = sub.add_parser('schedule', help='Configure backup schedule and retention')
    schedule.add_argument('--enabled', choices=('yes','no'), required=True)
    schedule.add_argument('--interval-minutes', type=int, required=True)
    schedule.add_argument('--retention', type=int, required=True)
    verify = sub.add_parser('verify', help='Verify stored backup integrity')
    verify.add_argument('backup_id')
    prepare = sub.add_parser('prepare-restore', help='Validate and extract to a separate empty staging directory; no live changes')
    prepare.add_argument('backup_id')
    prepare.add_argument('destination', type=Path)
    export = sub.add_parser('export', help='Copy a verified portable archive to a new local file')
    export.add_argument('backup_id')
    export.add_argument('destination', type=Path)
    register = sub.add_parser('import', help='Register a portable archive after verifying its trusted SHA256; does not restore')
    register.add_argument('archive', type=Path)
    register.add_argument('--sha256', required=True)
    sub.add_parser('restore-journals', help='Inspect retained manual restore transaction journals')
    recover = sub.add_parser('rollback', help='Recover the previous deployment from a durable restore journal while stopped')
    recover.add_argument('journal_id')
    recover.add_argument('--confirm', required=True, help='Exact phrase ROLLBACK <journal_id>')
    restore = sub.add_parser('restore', help='Manually restore a verified full backup while Rebecca is stopped')
    restore.add_argument('backup_id')
    restore.add_argument('--confirm', required=True, help='Exact phrase RESTORE <backup_id>')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    from backup import BackupStore, LocalFullProvider, BackupError
    try:
        cfg = load_config(args.config)
        store = BackupStore(Path(cfg['store']))
        action = args.command
        if action == 'list': result = store.list_backups()
        elif action == 'status': result = store.schedule_status()
        elif action == 'schedule': result = store.configure_schedule(enabled=args.enabled == 'yes', interval_minutes=args.interval_minutes, retention=args.retention)
        elif action == 'verify': result = verify_archive(store,cfg,args.backup_id)
        elif action == 'prepare-restore': result = store.prepare_restore(args.backup_id, args.destination)
        elif action == 'export': result = store.export_archive(args.backup_id, args.destination)
        elif action == 'import': result = store.register_archive(args.archive, args.sha256)
        elif action == 'restore-journals': result = store.restore_journals()
        elif action == 'rollback':
            if not all_services_stopped(cfg):
                raise ConfigurationError('Stop Rebecca and its configured dependent services before rollback')
            result = rollback_archive(store,cfg,args.journal_id,args.confirm)
        elif action == 'restore':
            if not all_services_stopped(cfg):
                raise ConfigurationError('Stop Rebecca and its configured dependent services before restoring; they will not be stopped automatically')
            if args.confirm!='RESTORE '+args.backup_id:raise ConfigurationError('Exact restore confirmation required')
            if backend(cfg)=='mysql':
                safety=store.create_backup(make_provider(cfg));result=restore_archive(store,cfg,args.backup_id,args.confirm);result['safety_backup']=safety['id']
            else:result=restore_archive(store,cfg,args.backup_id,args.confirm)
        elif action in ('backup', 'tick'):
            provider = make_provider(cfg)
            result = store.create_backup(provider, trigger='manual') if action == 'backup' else store.run_due(provider)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except (BackupError, ConfigurationError) as e:
        print(str(e), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        print('Backup operation failed. Verify configuration and local permissions.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
