#!/usr/bin/env python3
"""Loopback-only authenticated web control for the standalone Rebecca add-on."""
import argparse, base64, hashlib, hmac, html, json, os, re, secrets, shutil, sqlite3, stat, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from backup import BackupStore, LocalFullProvider, BackupError, SAFE_ID, HASH
from backup_manager import load_config, all_services_stopped, backend, make_provider, verify_archive, restore_archive, rollback_archive

MAX_JSON=16*1024
PAGE=Path(__file__).with_name('backup-web.html')
FONT=Path(__file__).with_name('backup-addon')/'fonts'/'Vazirmatn.woff2'
if not FONT.is_file():FONT=Path(__file__).with_name('fonts')/'Vazirmatn.woff2'
JOURNAL=re.compile(r'^restore-\d{8}T\d{6}Z-[a-f0-9]{12}$')


def systemctl(*args):
    p=subprocess.run(['systemctl',*args],capture_output=True,timeout=90,check=False)
    if p.returncode: raise BackupError('Service operation failed; check the journal and service status.')


def active(unit):
    return subprocess.run(['systemctl','is-active','--quiet',unit],timeout=15,check=False).returncode==0


class Control:
    def __init__(self,cfg):
        self.cfg=cfg; self.store=BackupStore(cfg['store']); self.lock=threading.Lock(); self.state_lock=threading.Lock(); self.job=None
    def provider(self):
        return make_provider(self.cfg)
    def jobs(self):
        with self.state_lock:return dict(self.job) if self.job else None
    def submit(self,label,func):
        if not self.lock.acquire(False): raise BackupError('Another operation is running. Please wait.')
        with self.state_lock:self.job={'id':secrets.token_hex(8),'label':label,'state':'running','message':'Operation started','time':time.time()}; identifier=self.job['id']
        def run():
            try:
                result=func()
                with self.state_lock:self.job.update(state='complete',message='Completed and verified',result=result)
            except BackupError as e:
                with self.state_lock:self.job.update(state='failed',message=str(e))
            except Exception:
                with self.state_lock:self.job.update(state='failed',message='Operation failed. Inspect the local service log and recovery journal.')
            finally:self.lock.release()
        threading.Thread(target=run,daemon=False,name='backup-web-job').start();return {'job_id':identifier}
    def snapshot(self):
        j=self.jobs()
        if self.lock.locked():return {'job':j,'busy':True}
        return {'job':j,'busy':False,'backups':self.store.list_backups(),'schedule':self.store.schedule_status(),'journals':[ {**{k:j.get(k) for k in ('id','backup_id','status','created_at')},'database_backend':'mysql' if 'mysql' in j else 'sqlite'} for j in self.store.restore_journals()], 'coverage':{'backend':'MySQL' if backend(self.cfg)=='mysql' else 'SQLite','roots':sorted(self.cfg['roots']),'remote_node_files':False},'services':{u:active(u) for u in [self.cfg['service'],*self.cfg.get('dependent_services',[])]}}
    def schedule(self,d):
        result=self.store.configure_schedule(d['enabled'],d['interval_minutes'],d['retention'])
        if d['enabled']:systemctl('enable','--now','backup-ava.timer')
        elif active('backup-ava.timer'):systemctl('disable','--now','backup-ava.timer')
        return result
    def maintenance(self,action,ident,confirm):
        # Verify the exact selected archive before stopping anything. No caller-supplied paths or units.
        if action=='restore':
            if confirm!='RESTORE '+ident:raise BackupError('Exact restore confirmation required.')
            verified=self.store.verify(ident)
            if verified['database_backend']!=backend(self.cfg):raise BackupError('Archive database engine differs from this deployment.')
        else:
            if confirm!='ROLLBACK '+ident:raise BackupError('Exact rollback confirmation required.')
            journal=next((x for x in self.store.restore_journals() if x['id']==ident),None)
            if journal is None or ('mysql' in journal)!=(backend(self.cfg)=='mysql'):
                raise BackupError('Recovery journal database engine differs from this deployment.')
        units=[*self.cfg.get('dependent_services',[]),self.cfg['service']]
        running=[u for u in units if active(u)]; timer=active('backup-ava.timer')
        if not running and action=='restore':raise BackupError('Rebecca services are not running. Review recovery state before proceeding.')
        if timer:systemctl('stop','backup-ava.timer')
        stopped=False; attempted=False; safe=False
        prior_journals={j['id'] for j in self.store.restore_journals()}
        try:
            for u in units:systemctl('stop',u)
            stopped=True
            if not all_services_stopped(self.cfg):raise BackupError('Not all configured services stopped.')
            # If recovering from a failed restore, the durable journal is the source of truth.
            # Never try to snapshot a potentially half-restored tree.
            safety=None
            if running or action=='restore':
                db=Path(self.cfg['database'])
                if backend(self.cfg)=='sqlite' and any(Path(str(db)+x).exists() for x in ('-wal','-shm')):
                    connection=sqlite3.connect(db)
                    try:
                        if connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]!=0:raise BackupError('SQLite checkpoint did not complete.')
                    finally:connection.close()
                safety=self.store.create_backup(self.provider(),trigger='manual')
                # The read-only snapshot may itself recreate empty SQLite sidecars.
                # Checkpoint again after the snapshot, while all services are stopped.
                if backend(self.cfg)=='sqlite' and any(Path(str(db)+x).exists() for x in ('-wal','-shm')):
                    connection=sqlite3.connect(db)
                    try:
                        if connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]!=0:raise BackupError('SQLite checkpoint did not complete.')
                    finally:connection.close()
            attempted=True
            if action=='restore':
                result=restore_archive(self.store,self.cfg,ident,confirm,lambda:all_services_stopped(self.cfg))
            else:result=rollback_archive(self.store,self.cfg,ident,confirm,lambda:all_services_stopped(self.cfg))
            if safety:result['safety_backup']=safety['id']
            if backend(self.cfg)=='sqlite':
                connection=sqlite3.connect(Path(self.cfg['database']).resolve().as_uri()+'?mode=ro',uri=True)
                try:
                    if connection.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise BackupError('Restored database integrity check failed; keep services stopped.')
                finally:connection.close()
            else:
                from backup_mysql import MySQLBackend
                db=MySQLBackend(self.cfg);db.info(db.schema);db.foreign_keys(db.schema)
            systemctl('daemon-reload')
            restart_units=running or units
            for u in reversed(restart_units):systemctl('start',u)
            if not all(active(u) for u in restart_units):raise BackupError('Restore completed, but a service did not restart; inspect recovery journal.')
            safe=True
            return result
        except Exception:
            # Fail closed after a restore attempt. Journal is authoritative; never start an uncertain deployment.
            if not attempted or (action=='restore' and {j['id'] for j in self.store.restore_journals()}==prior_journals):
                for u in reversed(running):
                    if not active(u):systemctl('start',u)
                safe=True
            raise
        finally:
            if timer and safe:systemctl('start','backup-ava.timer')


class Server(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True
    def __init__(self,addr,control,password):
        self.control=control;self.password_hash=hashlib.sha256(password.encode()).digest();self.csrf=secrets.token_urlsafe(32);self.fail_lock=threading.Lock();self.fails=[]
        self.allowed_hosts={f'127.0.0.1:{addr[1]}',f'localhost:{addr[1]}'}
        super().__init__(addr,Handler)
        if addr[1]==0:self.allowed_hosts={f'127.0.0.1:{self.server_port}',f'localhost:{self.server_port}'}


class Handler(BaseHTTPRequestHandler):
    server_version='RebeccaBackup'
    def setup(self):super().setup();self.connection.settimeout(180)
    def log_message(self,*a):pass
    def headers_common(self):
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Frame-Options','DENY');self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    def response(self,code,body,ctype='application/json; charset=utf-8'):
        if not isinstance(body,bytes):body=json.dumps(body,ensure_ascii=False).encode()
        self.send_response(code);self.headers_common();self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
    def auth(self,post=False):
        if self.headers.get('Host') not in self.server.allowed_hosts:self.response(403,{'error':'Invalid host'});return False
        raw=self.headers.get('Authorization','')
        good=False
        try:
            if raw.startswith('Basic ') and len(raw)<4096:
                u,p=base64.b64decode(raw[6:],validate=True).decode().split(':',1)
                good=hmac.compare_digest(u,'admin') and hmac.compare_digest(hashlib.sha256(p.encode()).digest(),self.server.password_hash)
        except (ValueError,UnicodeError):pass
        if not good:
            with self.server.fail_lock:
                now=time.monotonic();self.server.fails=[x for x in self.server.fails if now-x<60]
                if len(self.server.fails)>=12:self.response(429,{'error':'Too many sign-in attempts; wait a minute'});return False
                self.server.fails.append(now)
            self.send_response(401);self.headers_common();self.send_header('WWW-Authenticate','Basic realm="Rebecca Backup Ava", charset="UTF-8"');self.send_header('Content-Length','0');self.end_headers();return False
        if post and (not hmac.compare_digest(self.headers.get('X-Backup-CSRF',''),self.server.csrf) or self.headers.get('Origin') not in (None,'http://'+self.headers['Host'])):
            self.response(403,{'error':'Invalid request origin'});return False
        return True
    def json_body(self):
        if self.headers.get('Transfer-Encoding') or self.headers.get('Content-Type','').split(';')[0]!='application/json':raise BackupError('JSON required')
        n=int(self.headers.get('Content-Length','0'))
        if not 0<n<=MAX_JSON:raise BackupError('Invalid request size')
        d=json.loads(self.rfile.read(n));
        if not isinstance(d,dict):raise BackupError('Invalid request')
        return d
    def do_GET(self):
        if not self.auth():return
        path=urlsplit(self.path).path;c=self.server.control
        try:
            if path=='/':return self.response(200,PAGE.read_text().replace('__CSRF_TOKEN__',html.escape(self.server.csrf)).encode(),'text/html; charset=utf-8')
            if path=='/assets/Vazirmatn.woff2':return self.response(200,FONT.read_bytes(),'font/woff2')
            if path=='/favicon.ico':return self.response(204,b'','image/x-icon')
            if path=='/api/state':return self.response(200,c.snapshot())
            if path.startswith('/download/'):
                ident=path.removeprefix('/download/')
                if not SAFE_ID.fullmatch(ident):raise BackupError('Invalid backup')
                if not c.lock.acquire(False):raise BackupError('Another operation is running')
                try:
                    with tempfile.TemporaryDirectory(prefix='.download-',dir=c.store.root) as d:
                        f=Path(d)/'archive';m=c.store.export_archive(ident,f)
                        self.send_response(200);self.headers_common();self.send_header('Content-Type','application/octet-stream');self.send_header('Content-Disposition',f'attachment; filename="{ident}.rbfull"');self.send_header('Content-Length',str(m['bytes']));self.send_header('X-Archive-SHA256',m['sha256']);self.end_headers()
                        with f.open('rb') as src:shutil.copyfileobj(src,self.wfile,1024*1024)
                finally:c.lock.release()
                return
            self.response(404,{'error':'Not found'})
        except (BrokenPipeError,ConnectionResetError):pass
        except BackupError as e:self.response(400,{'error':str(e)})
        except Exception:self.response(500,{'error':'Operation failed'})
    def do_POST(self):
        if not self.auth(True):return
        p=urlsplit(self.path).path;c=self.server.control
        try:
            if p=='/api/upload':
                if self.headers.get('Transfer-Encoding'):raise BackupError('Content-Length required')
                n=int(self.headers.get('Content-Length','0'));digest=self.headers.get('X-Archive-SHA256','')
                if not 0<n<=c.store.max_bytes or not HASH.fullmatch(digest):raise BackupError('Valid size and trusted SHA-256 required')
                if shutil.disk_usage(c.store.root).free < n*3+100*1024*1024:raise BackupError('Insufficient free disk space')
                if not c.lock.acquire(False):raise BackupError('Another operation is running')
                try:
                    with tempfile.TemporaryDirectory(prefix='.upload-',dir=c.store.root) as d:
                        f=Path(d)/'archive';remaining=n
                        with f.open('xb') as out:
                            os.fchmod(out.fileno(),0o600)
                            while remaining:
                                b=self.rfile.read(min(1024*1024,remaining))
                                if not b:raise BackupError('Incomplete upload')
                                out.write(b);remaining-=len(b)
                        result=c.store.register_archive(f,digest)
                    return self.response(200,result)
                finally:c.lock.release()
            d=self.json_body();ident=d.get('id','')
            if p=='/api/backup':result=c.submit('Create full backup',lambda:c.store.create_backup(c.provider()))
            elif p=='/api/schedule':result=c.submit('Save schedule',lambda:c.schedule(d))
            elif p=='/api/verify' and isinstance(ident,str) and SAFE_ID.fullmatch(ident):result=c.submit('Verify backup',lambda:verify_archive(c.store,c.cfg,ident))
            elif p=='/api/restore' and isinstance(ident,str) and SAFE_ID.fullmatch(ident) and d.get('confirm')=='RESTORE '+ident:result=c.submit('Restore full panel',lambda:c.maintenance('restore',ident,d['confirm']))
            elif p=='/api/rollback' and isinstance(ident,str) and JOURNAL.fullmatch(ident) and d.get('confirm')=='ROLLBACK '+ident:result=c.submit('Roll back restore',lambda:c.maintenance('rollback',ident,d['confirm']))
            else:return self.response(400,{'error':'Invalid action or confirmation'})
            self.response(202,result)
        except (BackupError,ValueError,KeyError,TypeError) as e:self.response(400,{'error':str(e) if isinstance(e,BackupError) else 'Invalid request'})
        except Exception:self.response(500,{'error':'Operation failed'})


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--config',default='/etc/rebecca-backup-ava/config.json');p.add_argument('--password-file',default='/etc/rebecca-backup-ava/web-password');p.add_argument('--port',type=int,default=54184);args=p.parse_args()
    f=Path(args.password_file)
    if f.is_symlink() or not f.is_file() or stat.S_IMODE(f.stat().st_mode)&0o077:raise SystemExit('Private web password file required')
    secret=f.read_text().strip()
    if len(secret)<24:raise SystemExit('Web password must be at least 24 characters')
    cfg=load_config(args.config);Server(('127.0.0.1',args.port),Control(cfg),secret).serve_forever()

if __name__=='__main__':main()
