"""Local MySQL 8.4 full Rebecca backups and offline atomic table-swap recovery.

The application schema is the only database in scope. Imported SQL is executed
as a disposable account restricted to a generated staging schema, never root.
The existing MySQL instance remains running; Rebecca's writers must be stopped
for restore. Retained rollback schemas are part of the durable recovery journal.
"""
import contextlib, datetime as dt, hashlib, json, os, re, secrets, shlex, shutil, subprocess, tempfile
from pathlib import Path
from urllib.parse import urlsplit, unquote
from backup import (BackupError, CORE_TABLES, FORMAT, MAX_BYTES, HASH, _require,
    _sha, _stamp, _utc, _json_bytes, _atomic_json, _fsync_dir, _is_below,
    _inventory_roots, _snapshot_inventory, _check_env, _check_service_units,
    _check_path_coverage, _extract_staged, _write_archive, _path_no_symlink_final)

IDENT=re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
LABEL=re.compile(r"^[A-Za-z0-9_]+$")
SYSTEM_SCHEMAS={"mysql","sys","information_schema","performance_schema"}
def sys_platform_linux():return os.name=="posix" and Path("/proc").is_dir()
DUMP_FLAGS=["--single-transaction","--quick","--hex-blob","--no-tablespaces",
    "--set-gtid-purged=OFF","--column-statistics=0","--skip-lock-tables",
    "--skip-add-locks","--order-by-primary","--skip-comments","--skip-dump-date",
    "--skip-triggers","--skip-add-drop-table","--default-character-set=utf8mb4"]
def ident(v):
    _require(isinstance(v,str) and IDENT.fullmatch(v),"Unsupported MySQL identifier")
    return "`"+v+"`"
def literal(v):
    _require(isinstance(v,str) and IDENT.fullmatch(v),"Unsupported MySQL identifier")
    return "'"+v+"'"
def env_url(path):
    p=_path_no_symlink_final(path)
    _require(p.is_file() and p.stat().st_size<=2<<20,"Rebecca env file missing or oversized")
    value=None
    for line in p.read_text().splitlines():
        m=re.match(r"^\s*(?:export\s+)?SQLALCHEMY_DATABASE_URL\s*=\s*(.*?)\s*$",line)
        if m:
            tokens=shlex.split(m[1],comments=True)
            _require(len(tokens)==1,"Ambiguous Rebecca database URL")
            value=tokens[0]
    _require(bool(value),"Explicit Rebecca database URL required")
    return value
def parse_url(value):
    p=urlsplit(value)
    _require(p.scheme in ("mysql","mysql+pymysql") and p.hostname in ("127.0.0.1","localhost") and not p.query and not p.fragment,"Only local MySQL database URLs without options are supported")
    db=unquote(p.path.lstrip("/"));user=unquote(p.username or "");password=unquote(p.password or "")
    _require(IDENT.fullmatch(db) and db.lower() not in SYSTEM_SCHEMAS and not db.startswith("rbava_"),"A dedicated application schema is required")
    _require(IDENT.fullmatch(user) and user.lower()!="root" and password and not any(ord(c)<32 for c in password),"Dedicated MySQL application credentials required")
    return {"schema":db,"user":user,"password":password,"port":p.port or 3306}
def cfg_quote(value):
    _require(isinstance(value,str) and not any(ord(c)<32 for c in value),"Invalid client option")
    return '"'+value.replace("\\","\\\\").replace('"','\\"')+'"'
@contextlib.contextmanager
def client_options(user,password,port):
    with tempfile.TemporaryDirectory(prefix="rbmysql-client-") as td:
        p=Path(td)/"client.cnf"
        fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"w") as f:f.write("[client]\nprotocol=TCP\nhost=127.0.0.1\nport="+str(port)+"\nuser="+cfg_quote(user)+"\npassword="+cfg_quote(password)+"\n")
        yield "--defaults-file="+str(p)
def insert_digest(path):
    # mysqldump --skip-comments emits SQL INSERT statements on physical lines;
    # stream with a bounded chunk size even when an individual row is very large.
    h=hashlib.sha256();active=False;start=True
    with Path(path).open("rb") as f:
        while b:=f.readline(1<<20):
            if start:active=b.startswith(b"INSERT INTO ")
            if active:h.update(b)
            start=b.endswith(b"\n")
    return h.hexdigest()
class MySQLBackend:
    def __init__(self,cfg):
        self.cfg=cfg
        self.env=Path(cfg["env_file"])
        self.app=parse_url(env_url(self.env))
        self.schema=self.app["schema"]
        _require(cfg.get("database")==self.schema,"Configured schema does not match Rebecca's environment")
        if sys_platform_linux():
            try:
                result=subprocess.run(["systemctl","show",cfg["service"],"-p","MainPID","--value"],capture_output=True,text=True,timeout=10,check=False)
                pid=result.stdout.strip()
                if pid.isdigit() and int(pid)>0:
                    for part in Path("/proc",pid,"environ").read_bytes().split(b"\0"):
                        if part.startswith(b"SQLALCHEMY_DATABASE_URL="):
                            _require(parse_url(part.split(b"=",1)[1].decode())==self.app,"Running Rebecca database differs from its env file")
            except (OSError,subprocess.SubprocessError) as e:
                raise BackupError("Cannot verify running Rebecca database configuration") from e
        self.mysql=shutil.which("mysql");self.mysqldump=shutil.which("mysqldump")
        _require(self.mysql and self.mysqldump,"MySQL client and mysqldump are required")
        admin=cfg.get("mysql_admin_option_file")
        if admin:
            p=_path_no_symlink_final(admin)
            _require(p.is_file() and not p.stat().st_mode&0o077 and p.stat().st_uid==os.geteuid(),"MySQL admin option file must be private")
            self.root_opts=["--defaults-file="+str(p),"--protocol=SOCKET"]
        else:self.root_opts=["--no-defaults","--protocol=SOCKET","--user=root"]
        self.socket=cfg.get("mysql_socket")
        if self.socket:
            _require(Path(self.socket).is_absolute(),"MySQL socket must be absolute")
            self.root_opts+=["--socket="+self.socket]
        version,uuid,datadir=self.query("SELECT @@version,@@server_uuid,@@datadir")[0]
        self.version=version;self.uuid=uuid;self.datadir=Path(datadir).resolve()
        _require(version.startswith("8.4.") and "mariadb" not in version.lower(),"This beta requires local MySQL 8.4")
        with client_options(self.app["user"],self.app["password"],self.app["port"]) as option:
            rows=self.query("SELECT DATABASE(),@@server_uuid",opts=[option],database=self.schema)
            _require(rows==[[self.schema,self.uuid]],"Rebecca database account and root socket refer to different servers")
    def run(self,program,opts,args,*,sql=None,stdin=None,stdout=None,timeout=900):
        try:
            r=subprocess.run([program,*opts,*args],input=sql.encode() if sql is not None else None,stdin=stdin,
                stdout=stdout if stdout is not None else subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,check=False)
        except (OSError,subprocess.SubprocessError) as e:raise BackupError("MySQL client operation did not complete") from e
        _require(r.returncode==0,"MySQL client operation failed; check local database privileges/availability")
        return r.stdout
    def query(self,sql,*,opts=None,database=None):
        args=["--batch","--raw","--skip-column-names","--default-character-set=utf8mb4","--connect-timeout=5","--local-infile=0"]
        if database is not None:args+=["--database="+database]
        data=self.run(self.mysql,opts or self.root_opts,args,sql=sql)
        return [r.split("\t") for r in data.decode().splitlines()] if data else []
    def execute(self,sql):self.query(sql)
    def dump(self,schema,path,*,app=False):
        ident(schema)
        with Path(path).open("xb") as f:
            os.fchmod(f.fileno(),0o600)
            if app:
                _require(schema==self.schema,"Application dump schema mismatch")
                with client_options(self.app["user"],self.app["password"],self.app["port"]) as op:self.run(self.mysqldump,[op],DUMP_FLAGS+[schema],stdout=f)
            else:self.run(self.mysqldump,self.root_opts,DUMP_FLAGS+[schema],stdout=f)
            f.flush();os.fsync(f.fileno())
    def settings(self,schema):
        rows=self.query("SELECT DEFAULT_CHARACTER_SET_NAME,DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME="+literal(schema))
        _require(len(rows)==1 and all(LABEL.fullmatch(s) for s in rows[0]),"MySQL schema does not exist")
        return rows[0]
    def create_schema(self,schema,charset,collation):
        _require(schema.startswith("rbava_") and LABEL.fullmatch(charset) and LABEL.fullmatch(collation),"Unsafe staging schema")
        self.execute("CREATE DATABASE "+ident(schema)+" CHARACTER SET "+charset+" COLLATE "+collation)
    def drop_schema(self,schema):
        _require(schema.startswith("rbava_"),"Refusing to drop an application database")
        self.execute("DROP DATABASE IF EXISTS "+ident(schema))
    def names(self,schema,*,require_core=True):
        q=literal(schema)
        rows=self.query("SELECT TABLE_NAME,TABLE_TYPE,COALESCE(ENGINE,'') FROM information_schema.TABLES WHERE TABLE_SCHEMA="+q+" ORDER BY TABLE_NAME")
        _require(all(IDENT.fullmatch(n) and t=="BASE TABLE" and e=="InnoDB" for n,t,e in rows),"Views or non-InnoDB tables require a different backup provider")
        for table,column in (("TRIGGERS","TRIGGER_SCHEMA"),("ROUTINES","ROUTINE_SCHEMA"),("EVENTS","EVENT_SCHEMA")):
            _require(self.query("SELECT COUNT(*) FROM information_schema."+table+" WHERE "+column+"="+q)==[["0"]],"Triggers, routines or events are not supported by this atomic restore beta")
        _require(self.query("SELECT COUNT(*) FROM information_schema.KEY_COLUMN_USAGE WHERE REFERENCED_TABLE_NAME IS NOT NULL AND ((TABLE_SCHEMA="+q+" AND REFERENCED_TABLE_SCHEMA<>"+q+") OR (TABLE_SCHEMA<>"+q+" AND REFERENCED_TABLE_SCHEMA="+q+"))")==[["0"]],"Foreign keys across schemas are not supported")
        names=sorted(r[0] for r in rows)
        if require_core:
            _require(CORE_TABLES<=set(names) and bool(set(names)&{"jwt","auth_secrets"}),"Required Rebecca and auth tables missing")
            pk={r[0] for r in self.query("SELECT TABLE_NAME FROM information_schema.TABLE_CONSTRAINTS WHERE TABLE_SCHEMA="+q+" AND CONSTRAINT_TYPE='PRIMARY KEY'")}
            _require(set(names)<=pk,"Every MySQL table must have a primary key for deterministic verification")
            cols={r[0] for r in self.query("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA="+q+" AND TABLE_NAME='users'")}
            _require("credential_key" in cols or "user_credentials" in names,"Required user credential storage missing")
        return names
    def schema_digest(self,schema,names,*,ignore_counter=False):
        ddls=[]
        for n in names:
            data=self.run(self.mysql,self.root_opts,["--batch","--raw","--skip-column-names","--default-character-set=utf8mb4"],sql="SHOW CREATE TABLE "+ident(schema)+"."+ident(n)).decode()
            ddl=data.split("\t",1)[1].strip()
            ddl=re.sub(r" CHARACTER SET [A-Za-z0-9_]+(?= COLLATE [A-Za-z0-9_]+)","",ddl)
            # MySQL 8.4 reimport may spell an implicit nullable DEFAULT NULL explicitly.
            ddl=re.sub(r"(?m) DEFAULT NULL(,?)$",r"\1",ddl)
            ddl=ddl.replace(ident(schema)+".","")
            if ignore_counter:ddl=re.sub(r" AUTO_INCREMENT=[0-9]+","",ddl)
            ddls.append([n,ddl])
        return hashlib.sha256(_json_bytes(ddls)).hexdigest()
    def info(self,schema):
        names=self.names(schema);charset,collation=self.settings(schema)
        counts={n:int(v) for n,v in self.query(" UNION ALL ".join("SELECT "+literal(n)+",COUNT(*) FROM "+ident(schema)+"."+ident(n) for n in names))}
        # Canonical SHOW CREATE TABLE. Explicit CHARACTER SET before COLLATE is
        # semantically redundant: MySQL's dump/reimport may introduce it.
        return {"tables":len(names),"table_names":names,"rows":sum(counts.values()),"table_rows":counts,
            "remote_nodes":counts["nodes"],"schema_sha256":self.schema_digest(schema,names),
            "charset":charset,"collation":collation}
    def foreign_keys(self,schema):
        rows=self.query("SELECT TABLE_NAME,CONSTRAINT_NAME,COLUMN_NAME,REFERENCED_TABLE_NAME,REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA="+literal(schema)+" AND REFERENCED_TABLE_NAME IS NOT NULL ORDER BY TABLE_NAME,CONSTRAINT_NAME,ORDINAL_POSITION")
        groups={}
        for t,k,c,r,rc in rows:
            groups.setdefault((t,k,r),[]).append((c,rc))
        for (t,k,r),cols in groups.items():
            equality=" AND ".join("p."+ident(rc)+"=c."+ident(c) for c,rc in cols)
            notnull=" AND ".join("c."+ident(c)+" IS NOT NULL" for c,_ in cols)
            sql="SELECT COUNT(*) FROM "+ident(schema)+"."+ident(t)+" c WHERE "+notnull+" AND NOT EXISTS (SELECT 1 FROM "+ident(schema)+"."+ident(r)+" p WHERE "+equality+")"
            _require(self.query(sql)==[["0"]],"MySQL foreign-key integrity check failed")
    def quiet(self,schema):
        # No writer connections after configured panel services have stopped.
        # Root connection queries information_schema without selecting target DB.
        _require(self.query("SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE DB="+literal(schema)+" AND ID<>CONNECTION_ID()")==[["0"]],"MySQL target still has database connections; stop all writers")
    def import_stage(self,schema,payload,charset,collation):
        self.create_schema(schema,charset,collation)
        account="rbava_u_"+secrets.token_hex(8)
        password=secrets.token_urlsafe(36)
        acct=literal(account)+"@'127.0.0.1'"
        created=False
        try:
            self.execute("CREATE USER "+acct+" IDENTIFIED BY '"+password+"'")
            created=True
            # Deliberately omit FILE, global, event, trigger, routine, view and
            # grant privileges. The only writable schema is this scratch schema.
            # MySQL's database GRANT wildcard semantics depend on partial_revokes.
            # Escape literal underscores unless wildcard matching is disabled.
            partial=self.query("SELECT @@partial_revokes")
            grant_name=ident(schema) if partial==[["1"]] else "`"+schema.replace("_","\\_")+"`"
            self.execute("GRANT SELECT,INSERT,UPDATE,DELETE,CREATE,DROP,ALTER,INDEX,REFERENCES,LOCK TABLES ON "+grant_name+".* TO "+acct)
            with client_options(account,password,self.app["port"]) as option,Path(payload).open("rb") as f:
                self.run(self.mysql,[option],["--binary-mode","--local-infile=0","--default-character-set=utf8mb4","--database="+schema],stdin=f)
        except Exception:
            self.drop_schema(schema);raise
        finally:
            if created:self.execute("DROP USER IF EXISTS "+acct)
    def fingerprint(self,schema,work):
        info=self.info(schema)
        self.foreign_keys(schema)
        dump=Path(work)/("verify-"+secrets.token_hex(6)+".sql")
        try:self.dump(schema,dump);info["data_sha256"]=insert_digest(dump)
        finally:dump.unlink(missing_ok=True)
        return info
    def swap(self,target,old,new,oldnames,newnames):
        _require(old!=new and target==self.schema and old.startswith("rbava_") and new.startswith("rbava_"),"Unsafe schema swap")
        _require(self.names(target)==oldnames and self.names(old,require_core=False)==[] and self.names(new)==newnames,"Schema changed before atomic switch")
        self.quiet(target)
        parts=[ident(target)+"."+ident(n)+" TO "+ident(old)+"."+ident(n) for n in oldnames]
        parts += [ident(new)+"."+ident(n)+" TO "+ident(target)+"."+ident(n) for n in newnames]
        self.execute("SET SESSION lock_wait_timeout=15; SET FOREIGN_KEY_CHECKS=0; RENAME TABLE "+",".join(parts)+"; SET FOREIGN_KEY_CHECKS=1")
    def refs(self,schema,roots,base,optional):
        for table,column,is_json in (("xray_config","data",True),("nodes","xray_config",True),
                ("admins","subscription_settings",True),("subscription_settings","custom_templates_directory",False)):
            cols={r[0] for r in self.query("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA="+literal(schema)+" AND TABLE_NAME="+literal(table))}
            if column not in cols:continue
            # HEX protects arbitrary tabs/newlines in JSON from batch output.
            for row in self.query("SELECT HEX("+ident(column)+") FROM "+ident(schema)+"."+ident(table)+" WHERE "+ident(column)+" IS NOT NULL"):
                val=bytes.fromhex(row[0]).decode()
                if not val:continue
                if is_json:
                    from backup import JSON_PATH_KEYS
                    def walk(v):
                        if isinstance(v,dict):
                            for k,x in v.items():
                                if re.sub("[^a-z]","",k.lower()) in JSON_PATH_KEYS:_check_path_coverage(x,roots,base)
                                else:walk(x)
                        elif isinstance(v,list):
                            for x in v:walk(x)
                    try:walk(json.loads(val))
                    except json.JSONDecodeError as e:raise BackupError("Unparseable external-reference configuration") from e
                else:_check_path_coverage(val,roots,base)
        if "XRAY_JSON" in optional:
            rows=self.query("SELECT HEX(data) FROM "+ident(schema)+".xray_config WHERE data IS NOT NULL")
            _require(rows and all(isinstance(json.loads(bytes.fromhex(r[0]).decode()),dict) for r in rows),"Missing Xray config fallback and database-backed configuration")
class MySQLFullProvider:
    def __init__(self,cfg,max_bytes=MAX_BYTES):
        self.cfg=cfg;self.max_bytes=max_bytes;self.db=MySQLBackend(cfg)
        self.roots=_inventory_roots(cfg["roots"],set(cfg["required_roots"]))
        self.base=self.roots.get("app",self.db.env.parent)
        _require(not any(_is_below(self.db.datadir,r) or _is_below(r,self.db.datadir) for r in self.roots.values()),"Do not capture the active MySQL data directory")
    def preflight(self):
        optional=_check_env(self.db.env,self.roots,self.base)+_check_service_units(self.roots,self.base)
        for p in self.cfg.get("required_paths",[]):_check_path_coverage(p,self.roots,self.base)
        self.db.names(self.db.schema)
        return optional
    def build(self,destination):
        dest=Path(destination).resolve()
        _require(not any(_is_below(dest,r) for r in self.roots.values()),"Backup storage overlaps a source root")
        optional=self.preflight()
        with tempfile.TemporaryDirectory(prefix="rb-mysql-",dir=dest.parent) as wd:
            work=Path(wd);payload=work/"database.sql"
            before,objects,fs_bytes,files=_snapshot_inventory(self.roots,set(),self.max_bytes)
            initial_names=self.db.names(self.db.schema);charset,collation=self.db.settings(self.db.schema)
            initial_ddl=self.db.schema_digest(self.db.schema,initial_names,ignore_counter=True)
            self.db.dump(self.db.schema,payload,app=True)
            _require(payload.stat().st_size+fs_bytes<=self.max_bytes,"Database and files exceed configured backup size bound")
            stage="rbava_stage_"+secrets.token_hex(8)
            self.db.import_stage(stage,payload,charset,collation)
            try:
                info=self.db.fingerprint(stage,work)
                _require(info["table_names"]==initial_names==self.db.names(self.db.schema),"MySQL table inventory changed during capture")
                _require(initial_ddl==self.db.schema_digest(stage,initial_names,ignore_counter=True)==self.db.schema_digest(self.db.schema,initial_names,ignore_counter=True),"MySQL schema changed during capture")
                _require(info["data_sha256"]==insert_digest(payload),"Logical MySQL snapshot round-trip data differed")
                self.db.refs(stage,self.roots,self.base,optional)
                manifest={"format":FORMAT,"version":1,"created_at":_stamp(),"deployment":"binary",
                    "database":{"backend":"mysql","payload":"database.sql","size":payload.stat().st_size,"sha256":_sha(payload),
                        "source_schema":self.db.schema,"server_version":self.db.version,"required_tables":sorted(CORE_TABLES),"restore_verification":"isolated-reimport",**info},
                    "roots":{k:str(v) for k,v in sorted(self.roots.items())},"required_roots":sorted(self.roots),"entries":before,
                    "coverage":{"scope":"complete-declared-panel-host-inventory","consistency":"mysql-single-transaction-isolated-reimport-files-verified-stable",
                        "remote_node_files":"not-included; central node settings/configs and recorded history are in database",
                        "external_dependencies":"local MySQL application schema and declared panel roots; server accounts and remote node OS files separate",
                        "optional_legacy_absences":optional,"files":files,"file_bytes":fs_bytes}}
                _write_archive(dest,manifest,objects,payload)
                second,_,_,_=_snapshot_inventory(self.roots,set(),self.max_bytes)
                _require(before==second,"Required local files changed during backup; retry")
                return manifest
            finally:self.db.drop_schema(stage)

def _match_manifest(db,m,info):
    d=m["database"]
    _require(d["backend"]=="mysql" and d.get("source_schema")==db.schema and d.get("restore_verification")=="isolated-reimport","MySQL archive schema/verification mismatch")
    for k in ("tables","table_names","rows","table_rows","remote_nodes","schema_sha256","charset","collation","data_sha256"):
        _require(d.get(k)==info.get(k),"Logical MySQL snapshot fingerprint mismatch")

def _mysql_journal(store,jid):
    _require(re.fullmatch(r"restore-\d{8}T\d{6}Z-[a-f0-9]{12}",jid or ""),"Invalid restore journal ID")
    p=store.root/(jid+".json")
    _require(p.is_file() and not p.is_symlink() and p.stat().st_size<=1<<20,"Restore journal unavailable")
    j=json.loads(p.read_text())
    _require(j.get("format")=="rb-restore-journal-v1" and j.get("id")==jid and isinstance(j.get("mysql"),dict),"Not a MySQL recovery journal")
    return p,j

def _staged_env(cfg,roots,stages):
    env=Path(cfg["env_file"])
    matching=[name for name,r in roots.items() if _is_below(env,r)]
    _require(len(matching)==1,"Environment file is not in the file inventory")
    name=matching[0]
    return stages[name]/env.relative_to(roots[name])

def _validate_recovery_items(store,cfg,j):
    expected={n:Path(v).resolve() for n,v in cfg["roots"].items()}
    stamp=j["id"].removeprefix("restore-")
    items=j.get("items",[])
    _require(isinstance(items,list) and {r["label"] for r in items}==set(expected) and len(items)==len(expected),"Recovery roots no longer match configuration")
    for item in items:
        target,rb=Path(item["target"]),Path(item["rollback"])
        reject=target.with_name(target.name+".rb-mysql-rejected-"+stamp)
        _require(target==expected[item["label"]] and target!=Path("/") and not target.is_symlink() and not rb.is_symlink() and not reject.is_symlink(),"Unsafe recovery path")
        _require(rb==target.with_name(target.name+".rb-rollback-"+stamp) and not _is_below(target,store.root) and not _is_below(store.root,target),"Unexpected recovery sibling")
        if rb.exists():
            _require(not (target.exists() and reject.exists()),"Ambiguous recovery target")
        else:
            _require(target.exists() and item["state"] in ("pending","moving-original","rollback-restoring","rolled-back"),"Missing recovery sibling; keep services stopped")
    return items

def _recover_locked(store,db,cfg,j,path,quiesced):
    _require(quiesced() is True,"Panel must remain stopped")
    if j["status"]=="rolled-back":return {"journal_id":j["id"],"rolled_back":True,"already_complete":True}
    items=_validate_recovery_items(store,cfg,j)
    m=j["mysql"];stamp=j["id"].removeprefix("restore-").replace("-","").lower()
    target=m["target"];stage=m["stage"];old=m["rollback"];rejected=m["rejected"]
    _require(target==db.schema and stage=="rbava_s_"+stamp and old=="rbava_r_"+stamp and rejected=="rbava_x_"+stamp,"Recovery database names mismatch")
    _require(all(IDENT.fullmatch(v) for v in m["old_names"]+m["new_names"]),"Invalid journal table list")
    db.quiet(target)
    j["status"]="recovering";_atomic_json(path,j)
    oldnames=db.names(old,require_core=False);newnames=db.names(stage,require_core=False)
    current=db.names(target)
    if oldnames==m["old_names"] and not newnames:
        with tempfile.TemporaryDirectory(prefix="rbmysql-prior-validate-",dir=store.root) as wd:
            _require(db.fingerprint(old,Path(wd))==m["old_info"],"Retained rollback schema failed verification; no database switch performed")
        # Atomic reverse switch: preserve the entire current schema in a new
        # rejected schema, even if additional tables were added after restore.
        matches=db.query("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME="+literal(rejected))
        if matches==[["0"]]:db.create_schema(rejected,*db.settings(target))
        _require(db.names(rejected,require_core=False)==[],"Rejected schema already contains tables")
        m["state"]="reversing";_atomic_json(path,j)
        db.swap(target,rejected,old,current,m["old_names"])
        m["state"]="reversed";_atomic_json(path,j)
    elif not oldnames and newnames==m["new_names"] and current==m["old_names"]:
        m["state"]="not-swapped";_atomic_json(path,j)
    elif not oldnames and not newnames and current==m["old_names"]:
        _require(db.query("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME="+literal(rejected))==[["1"]] and bool(db.names(rejected,require_core=False)),"Cannot determine previous MySQL switch state")
        m["state"]="reversed";_atomic_json(path,j)
    else:raise BackupError("Ambiguous MySQL table-switch state; keep services stopped")
    # Verify original schema after reversing (including every row).
    with tempfile.TemporaryDirectory(prefix="rbmysql-recover-",dir=store.root) as wd:
        actual=db.fingerprint(target,Path(wd))
        _require(actual==m["old_info"],"Original MySQL fingerprint differs after recovery; keep services stopped")
    stamp0=j["id"].removeprefix("restore-")
    for item in reversed(items):
        _require(quiesced() is True,"Panel resumed during recovery")
        target_path,rb=Path(item["target"]),Path(item["rollback"])
        reject=target_path.with_name(target_path.name+".rb-mysql-rejected-"+stamp0)
        if rb.exists():
            item["state"]="rollback-restoring";_atomic_json(path,j)
            if target_path.exists():
                os.replace(target_path,reject);_fsync_dir(target_path.parent)
            os.replace(rb,target_path);_fsync_dir(target_path.parent)
        item["state"]="rolled-back";_atomic_json(path,j)
    j["status"]="rolled-back";j["rollback_at"]=_stamp();_atomic_json(path,j)
    return {"journal_id":j["id"],"rolled_back":True,"database_backend":"mysql","restart_required_by_operator":True}

def recover_mysql(store,cfg,jid,confirmation,quiesced):
    _require(confirmation=="ROLLBACK "+jid,"Explicit rollback confirmation required")
    _require(quiesced() is True,"Stop Rebecca before MySQL recovery")
    with store._locked():
        p,j=_mysql_journal(store,jid)
        # When a crash occurred while the app root was moved, the original env
        # still exists in its retained sibling. Read it only as credentials.
        tmp_cfg=dict(cfg)
        if not Path(cfg["env_file"]).is_file():
            env=Path(cfg["env_file"])
            for item in _validate_recovery_items(store,cfg,j):
                target=Path(item["target"])
                if _is_below(env,target):
                    tmp_cfg["env_file"]=str(Path(item["rollback"])/env.relative_to(target));break
        return _recover_locked(store,MySQLBackend(tmp_cfg),cfg,j,p,quiesced)

def restore_mysql(store,cfg,bid,confirmation,quiesced):
    _require(confirmation=="RESTORE "+bid,"Explicit restore confirmation required")
    _require(quiesced() is True,"Rebecca must be stopped before MySQL restore")
    with store._locked():
        m,meta=store._verified(bid)
        db=MySQLBackend(cfg);d=m["database"]
        _require(d["backend"]=="mysql" and d.get("restore_verification")=="isolated-reimport" and d.get("source_schema")==db.schema,"Selected backup does not match the configured MySQL schema")
        _require(db.settings(db.schema)==[d["charset"],d["collation"]],"Target MySQL schema charset/collation differs")
        roots=_inventory_roots(cfg["roots"],set(m["required_roots"]))
        _require({k:str(v) for k,v in roots.items()}==m["roots"],"This MySQL beta requires matching declared deployment paths")
        _require(not any(_is_below(root,db.datadir) or _is_below(db.datadir,root) or _is_below(store.root,root) or _is_below(root,store.root) for root in roots.values()),"Unsafe MySQL restore roots")
        db.quiet(db.schema)
        stamp=_utc().strftime("%Y%m%dT%H%M%SZ")+"-"+secrets.token_hex(6)
        suffix=stamp.replace("-","").lower();stage="rbava_s_"+suffix;old="rbava_r_"+suffix;reject="rbava_x_"+suffix
        journal=None;path=None;stage_exists=False;old_exists=False;holders=[]
        with tempfile.TemporaryDirectory(prefix=".mysql-restore-",dir=store.root) as wd:
            work=Path(wd);payload=work/"database.sql";stages={};rollback={}
            try:
                for n,r in roots.items():
                    holder=Path(tempfile.mkdtemp(prefix=".rb-stage-",dir=r.parent));holder.chmod(0o700);holders.append(holder)
                    stages[n]=holder/"item";rollback[n]=r.with_name(r.name+".rb-rollback-"+stamp)
                    _require(not rollback[n].exists() and not rollback[n].is_symlink(),"Restore rollback sibling already exists")
                _extract_staged(store._path(bid),m,stages,payload,metadata=True,final_roots=roots)
                archive_app=parse_url(env_url(_staged_env(cfg,roots,stages)))
                _require(archive_app==db.app,"Archived MySQL credentials differ; provision matching application credentials before restoring")
                db.import_stage(stage,payload,d["charset"],d["collation"]);stage_exists=True
                newinfo=db.fingerprint(stage,work);_match_manifest(db,m,newinfo)
                oldinfo=db.fingerprint(db.schema,work)
                db.create_schema(old,*db.settings(db.schema));old_exists=True
                _require(quiesced() is True,"Panel resumed during MySQL preflight")
                jid="restore-"+stamp;path=store.root/(jid+".json")
                journal={"format":"rb-restore-journal-v1","id":jid,"backup_id":bid,"status":"prepared","created_at":_stamp(),
                    "items":[{"label":n,"target":str(r),"staged":str(stages[n]),"rollback":str(rollback[n]),"state":"pending"} for n,r in roots.items()],
                    "mysql":{"target":db.schema,"stage":stage,"rollback":old,"rejected":reject,"state":"prepared",
                        "old_names":oldinfo["table_names"],"new_names":newinfo["table_names"],"old_info":oldinfo}}
                _atomic_json(path,journal)
                for item in journal["items"]:
                    _require(quiesced() is True,"Panel resumed during file replacement")
                    target,rb,st=Path(item["target"]),Path(item["rollback"]),Path(item["staged"])
                    item["state"]="moving-original";_atomic_json(path,journal)
                    os.replace(target,rb);_fsync_dir(target.parent)
                    item["state"]="original-moved";_atomic_json(path,journal)
                    os.replace(st,target);_fsync_dir(target.parent)
                    item["state"]="installed";_atomic_json(path,journal)
                _require(quiesced() is True,"Panel resumed before MySQL switch")
                journal["mysql"]["state"]="swapping";_atomic_json(path,journal)
                db.swap(db.schema,old,stage,oldinfo["table_names"],newinfo["table_names"])
                journal["mysql"]["state"]="swapped";_atomic_json(path,journal)
                _match_manifest(db,m,db.fingerprint(db.schema,work))
                for e in m["entries"]:
                    p=roots[e["root"]]/e["rel"]
                    if e["kind"]=="file":_require(p.is_file() and not p.is_symlink() and _sha(p)==e["sha256"],"Restored file digest mismatch")
                    elif e["kind"]=="directory":_require(p.is_dir() and not p.is_symlink(),"Restored directory missing")
                    else:_require(p.is_symlink(),"Restored symlink missing")
                journal["status"]="completed";journal["completed_at"]=_stamp();_atomic_json(path,journal)
                # Retain the old schema and empty staging schema as a recoverable
                # transaction; the backup retention rule never drops rollback data.
                return {"backup_id":bid,"restored":True,"roots":len(roots),"database_backend":"mysql","journal_id":jid,"rollback_schema":old,
                    "rollback_paths":[str(x) for x in rollback.values()],"restart_required_by_operator":True}
            except Exception as original:
                if journal is not None and path.is_file():
                    try:_recover_locked(store,db,cfg,journal,path,quiesced)
                    except Exception:
                        journal["status"]="rollback-incomplete";_atomic_json(path,journal)
                        raise BackupError("MySQL restore failed; recovery incomplete. Keep services stopped and use retained journal.") from original
                else:
                    if stage_exists:db.drop_schema(stage)
                    if old_exists:db.drop_schema(old)
                if isinstance(original,BackupError):raise original
                raise BackupError("MySQL restore failed; previous deployment preserved or restored") from original
            finally:
                # Staged original copies are redundant only after journal tracking.
                if journal is None or journal.get("status") in ("completed","rolled-back"):
                    for h in holders:shutil.rmtree(h,ignore_errors=True)

def verify_mysql(store,cfg,bid):
    """Checksum verification plus a fresh restricted reimport for MySQL archives."""
    import tarfile
    with store._locked():
        m,meta=store._verified(bid)
        if m["database"]["backend"]!="mysql":
            from backup import _summary
            return {**_summary(bid,m,meta["bytes"],meta["trigger"]),"sha256":meta["sha256"]}
        db=MySQLBackend(cfg);d=m["database"]
        _require(d.get("source_schema")==db.schema,"MySQL backup is for another schema")
        with tempfile.TemporaryDirectory(prefix=".mysql-verify-",dir=store.root) as wd:
            work=Path(wd);p=work/"database.sql"
            with tarfile.open(store._path(bid),"r:gz") as a:
                member=a.getmember("database.sql")
                with a.extractfile(member) as f,p.open("xb") as out:
                    os.fchmod(out.fileno(),0o600);shutil.copyfileobj(f,out)
            _require(_sha(p)==d["sha256"],"Logical payload checksum mismatch")
            stage="rbava_stage_"+secrets.token_hex(8)
            db.import_stage(stage,p,d["charset"],d["collation"])
            try:_match_manifest(db,m,db.fingerprint(stage,work))
            finally:db.drop_schema(stage)
        from backup import _summary
        return {**_summary(bid,m,meta["bytes"],meta["trigger"]),"sha256":meta["sha256"],"logical_restore_verified":True}
