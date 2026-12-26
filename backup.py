"""Private, verified Rebecca full-panel backup store.

No live native restore calls. SQLite recovery requires an explicitly quiesced
target, and returns retained rollback paths. Native export is an optional
logical DB source; a remote archive alone is not proof of complete coverage.
"""
from __future__ import annotations
import base64,contextlib,datetime as dt,fcntl,gzip,hashlib,io,json,os,re,secrets,shlex,shutil,sqlite3,stat,tarfile,tempfile,threading,time
from pathlib import Path,PurePosixPath
import urllib.parse,urllib.request,urllib.error
from typing import Callable

FORMAT="rebecca-ava-full-v1"
EXT=".rbfull"
MAX_BYTES=32<<30
MAX_ENTRIES=250_000
MAX_MANIFEST=128<<20
CORE_TABLES=frozenset({"users","admins","nodes","node_user_usages","panel_settings"})
SAFE_LABEL=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_ID=re.compile(r"^rb-\d{8}T\d{6}Z-[a-f0-9]{12}$")
HASH=re.compile(r"^[a-f0-9]{64}$")
ENV_PATHS=frozenset({
 "REBECCA_CONFIG_DIR","REBECCA_DATA_DIR","REBECCA_APP_DIR","REBECCA_ENV_FILE",
 "REBECCA_CONTROL_TLS_CERT","REBECCA_CONTROL_TLS_KEY","REBECCA_CONTROL_TLS_CA",
 "UVICORN_SSL_CERTFILE","UVICORN_SSL_KEYFILE","REBECCA_NODE_PROXY_KEY_FILE",
 "REBECCA_NODE_INSTALL_ARTIFACT_DIR","REBECCA_CERT_BASE","REBECCA_EXTERNAL_APPS_BASE",
 "REBECCA_SPONSOR_CACHE_DIR","REBECCA_BINARY_METADATA_FILE","REBECCA_INSTALL_MODE_FILE",
 "XRAY_JSON","XRAY_ASSETS_DIR","XRAY_LOG_DIR","XRAY_EXECUTABLE_PATH",
})
JSON_PATH_KEYS=frozenset({"certificatefile","keyfile","cafile","trustfile","customtemplatesdirectory"})
class BackupError(RuntimeError): pass
def _require(ok,msg):
 if not ok: raise BackupError(msg)
def _utc(now=None):
 x=now or dt.datetime.now(dt.timezone.utc)
 _require(x.tzinfo is not None,"UTC-aware timestamp required")
 return x.astimezone(dt.timezone.utc)
def _stamp(now=None):return _utc(now).isoformat(timespec="microseconds").replace("+00:00","Z")
def _parse(s):return dt.datetime.fromisoformat(s.replace("Z","+00:00")).astimezone(dt.timezone.utc)
def _sha(path):
 h=hashlib.sha256()
 fd=os.open(str(path),os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
 with os.fdopen(fd,"rb") as f:
  _require(stat.S_ISREG(os.fstat(f.fileno()).st_mode),"Only regular file digests are permitted")
  for b in iter(lambda:f.read(1<<20),b""):h.update(b)
 return h.hexdigest()
def _json_bytes(v):return (json.dumps(v,ensure_ascii=False,separators=(",",":"),sort_keys=True)+"\n").encode()
def _private_dir(path):
 p=Path(path)
 _require(not p.is_symlink(),"Private directory cannot be a symlink")
 p.mkdir(mode=0o700,parents=True,exist_ok=True)
 _require(p.is_dir() and p.stat().st_uid==os.geteuid(),"Private storage must be owned by this process")
 os.chmod(p,0o700);return p.resolve()
def _fsync_dir(p):
 fd=os.open(str(p),os.O_RDONLY)
 try:os.fsync(fd)
 finally:os.close(fd)
def _atomic_json(path,value):
 p=Path(path)
 fd,tmp=tempfile.mkstemp(prefix=".state-",dir=p.parent)
 try:
  with os.fdopen(fd,"wb") as f:f.write(_json_bytes(value));f.flush();os.fsync(f.fileno())
  os.replace(tmp,p);os.chmod(p,0o600);_fsync_dir(p.parent)
 finally:
  if os.path.exists(tmp):os.unlink(tmp)
def _is_below(path,root):
 try:Path(path).relative_to(root);return True
 except ValueError:return False
def _path_no_symlink_final(v):
 p=Path(v)
 _require(p.is_absolute(),"Only absolute reviewed deployment paths are accepted")
 _require(not p.is_symlink(),"Deployment root cannot itself be a symlink")
 return p.resolve()
def _safe_rel(s):
 if s=="":return True
 p=PurePosixPath(s)
 return not p.is_absolute() and "\\" not in s and "\x00" not in s and all(i not in (".","..","") for i in p.parts) and p.as_posix()==s
def _xattrs(path):
 if not hasattr(os,"listxattr"):return {}
 try:
  return {k:base64.b64encode(os.getxattr(path,k,follow_symlinks=False)).decode() for k in sorted(os.listxattr(path,follow_symlinks=False))}
 except OSError as e:raise BackupError("File extended attributes could not be captured") from e
def _metadata(path,st):
 return {"mode":stat.S_IMODE(st.st_mode),"uid":st.st_uid,"gid":st.st_gid,"mtime_ns":st.st_mtime_ns,"xattrs":_xattrs(path)}
def _snapshot_inventory(roots,skips,max_bytes):
 records=[];objects={};size=0;files=0;inode_entries={}
 def visit(name,root,p,relative):
  nonlocal size,files
  p=Path(p)
  if p in skips: return
  _require(len(records)<MAX_ENTRIES,"File inventory entry limit exceeded")
  s=p.lstat();meta=_metadata(p,s)
  row={"root":name,"rel":relative,**meta}
  if stat.S_ISDIR(s.st_mode):
   row["kind"]="directory";records.append(row)
   for child in sorted(p.iterdir(),key=lambda x:x.name):
    rel=child.name if not relative else relative+"/"+child.name
    _require(_safe_rel(rel),"Unsupported file path")
    visit(name,root,child,rel)
  elif stat.S_ISREG(s.st_mode):
   size+=s.st_size;files+=1
   _require(size<=max_bytes,"Full file inventory exceeds configured size bound")
   digest=_sha(p);after=p.lstat()
   _require((s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)==(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns),"File changed during capture")
   row.update(kind="file",size=s.st_size,sha256=digest)
   if s.st_nlink>1:inode_entries.setdefault((s.st_dev,s.st_ino),[]).append((row,s.st_nlink))
   records.append(row);objects.setdefault(digest,p)
  elif stat.S_ISLNK(s.st_mode):
   raw=os.readlink(p)
   _require("\x00" not in raw,"Invalid symlink")
   try:target=p.resolve(strict=True)
   except (OSError,RuntimeError) as e:raise BackupError("Dangling or cyclic symlink in required roots") from e
   matches=[(n,r) for n,r in roots.items() if _is_below(target,r)]
   _require(len(matches)==1,"Symlink target outside the declared backup roots")
   target_name,target_root=matches[0]
   _require(target not in skips,"Symlink points to a separately managed database file")
   row.update(kind="symlink",link=raw,target_root=target_name,target_rel=target.relative_to(target_root).as_posix() if target!=target_root else "")
   records.append(row)
  else:raise BackupError("Special filesystem object cannot be safely restored; inventory incomplete")
 for name,root in sorted(roots.items()):visit(name,root,root,"")
 for _,items in inode_entries.items():
  expected=items[0][1]
  _require(len(items)==expected,"Hard link extends outside the declared backup roots")
  first=items[0][0]
  for row,_ in items[1:]:row["hardlink_to"]=[first["root"],first["rel"]]
 return records,objects,size,files
def _sqlite_info(path,required_tables=CORE_TABLES):
 p=Path(path)
 _require(p.is_file() and not p.is_symlink(),"SQLite payload absent")
 with p.open("rb") as f:_require(f.read(16)==b"SQLite format 3\x00","Not a SQLite database")
 db=sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True)
 try:
  db.execute("PRAGMA query_only=ON")
  _require(db.execute("PRAGMA quick_check").fetchall()==[("ok",)],"SQLite quick_check failed")
  rows=db.execute("SELECT name,COALESCE(sql,'') FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
  names={r[0] for r in rows}
  _require(set(required_tables)<=names,"Required Rebecca database tables missing")
  _require(bool(names&{"jwt","auth_secrets"}),"Required Rebecca authentication secret table missing")
  user_cols={r[1] for r in db.execute("PRAGMA table_info(users)")}
  _require("credential_key" in user_cols or "user_credentials" in names,"Required user credential storage missing")
  table_rows=0
  for name in sorted(names):
   q='"'+name.replace('"','""')+'"';table_rows+=db.execute("SELECT COUNT(*) FROM "+q).fetchone()[0]
  return {"tables":len(names),"table_names":sorted(names),"rows":table_rows,
          "schema_sha256":hashlib.sha256(_json_bytes(rows)).hexdigest(),
          "remote_nodes":db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] if "nodes" in names else 0}
 finally:db.close()
def _check_path_coverage(value,roots,base,allow_absent=False):
 if not isinstance(value,str) or not value.strip():return True
 v=value.strip()
 _require("$" not in v and "\x00" not in v,"Variable-expanded external path needs explicit inventory review")
 p=Path(v)
 if not p.is_absolute():p=base/p
 try:resolved=p.resolve(strict=True)
 except (OSError,RuntimeError) as e:
  if allow_absent and not p.exists() and not p.is_symlink() and any(_is_below(p.resolve(strict=False),r) for r in roots.values()):return False
  raise BackupError("Configured referenced file or directory missing") from e
 _require(any(_is_below(resolved,r) for r in roots.values()),"Configured external path absent from backup root inventory")
 return True
def _check_env(env,roots,base):
 absent=[]
 if env is None:return absent
 _require(env.is_file() and not env.is_symlink(),"Required Rebecca env file absent or symlinked")
 _require(env.stat().st_size<=2<<20,"Environment file too large")
 _check_path_coverage(str(env),roots,base)
 for line in env.read_text(encoding="utf-8").splitlines():
  m=re.match(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*$",line)
  if not m or m[1] not in ENV_PATHS:continue
  try:toks=shlex.split(m[2],comments=True)
  except ValueError as e:raise BackupError("Unresolved deployment environment assignment") from e
  if not toks:continue
  _require(len(toks)==1,"Unresolved deployment environment path")
  if not _check_path_coverage(toks[0],roots,base,allow_absent=(m[1]=="XRAY_JSON")):absent.append(m[1])
 return absent
def _check_service_units(roots,base):
 absent=[]
 for _,root in roots.items():
  if root.is_file() and root.suffix==".service":
   files=[root]
   dropins=root.with_name(root.name+".d")
   if dropins.exists():
    _check_path_coverage(str(dropins),roots,base)
    files.extend(sorted(dropins.glob("*.conf")))
   for f in files:
    _require(f.is_file() and f.stat().st_size<=2<<20,"Service unit/drop-in unavailable")
    for line in f.read_text(encoding="utf-8").splitlines():
     match=re.match(r"^\s*(EnvironmentFile|WorkingDirectory)\s*=\s*(.*?)\s*$",line)
     if not match or not match[2]:continue
     try:values=shlex.split(match[2],comments=True)
     except ValueError as e:raise BackupError("Unresolved service unit path") from e
     _require(len(values)==1,"Unresolved service unit path")
     value=values[0];optional=match[1]=="EnvironmentFile" and value.startswith("-")
     if optional:value=value[1:]
     _require("%" not in value and "*" not in value and "?" not in value,"Dynamic service unit path needs explicit inventory")
     if not _check_path_coverage(value,roots,base,allow_absent=optional):absent.append("optional-systemd-environment-file")
 return absent
def _check_db_refs(path,roots,base):
 db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
 def walk(v):
  if isinstance(v,dict):
   for k,x in v.items():
    if re.sub("[^a-z]","",k.lower()) in JSON_PATH_KEYS:_check_path_coverage(x,roots,base)
    else:walk(x)
  elif isinstance(v,list):
   for x in v:walk(x)
 try:
  for table,column,is_json in (("xray_config","data",True),("nodes","xray_config",True),
      ("admins","subscription_settings",True),("subscription_settings","custom_templates_directory",False)):
   cols={r[1] for r in db.execute("PRAGMA table_info("+table+")")}
   if column not in cols:continue
   for value, in db.execute("SELECT "+column+" FROM "+table+" WHERE "+column+" IS NOT NULL"):
    if not value:continue
    if is_json:
     try:walk(json.loads(value))
     except json.JSONDecodeError as e:raise BackupError("Unparseable external-reference configuration") from e
    else:_check_path_coverage(value,roots,base)
 finally:db.close()
def _write_archive(dest,manifest,objects,db_path):
 with Path(dest).open("xb") as raw:
  os.fchmod(raw.fileno(),0o600)
  with gzip.GzipFile(filename="",mode="wb",fileobj=raw,mtime=0) as gz:
   with tarfile.open(fileobj=gz,mode="w",format=tarfile.PAX_FORMAT) as tar:
    b=_json_bytes(manifest);_require(len(b)<=MAX_MANIFEST,"Manifest size bound exceeded")
    ti=tarfile.TarInfo("manifest.json");ti.size=len(b);ti.mode=0o600;tar.addfile(ti,io.BytesIO(b))
    def add(name,p):
     fd=os.open(str(p),os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
     with os.fdopen(fd,"rb") as f:
      st=os.fstat(f.fileno());_require(stat.S_ISREG(st.st_mode),"Captured file became a special object")
      ti=tarfile.TarInfo(name);ti.size=st.st_size;ti.mode=0o600;tar.addfile(ti,f)
    add(manifest["database"]["payload"],db_path)
    for h,p in sorted(objects.items()):add("objects/"+h,p)
  raw.flush();os.fsync(raw.fileno())
def _inventory_roots(roots,required):
 _require(isinstance(roots,dict) and roots,"Explicit full-file root inventory is required")
 _require(bool(required) and set(required)<=set(roots),"Missing required deployment root labels")
 out={}
 for name,v in roots.items():
  _require(isinstance(name,str) and SAFE_LABEL.fullmatch(name),"Invalid root label")
  p=_path_no_symlink_final(v)
  _require(p.exists() and (p.is_dir() or p.is_file()),"Required root absent")
  _require(p!=Path("/"),"Refusing whole-machine root")
  out[name]=p
 for n,p in out.items():
  _require(not any(m!=n and (_is_below(p,q) or _is_below(q,p)) for m,q in out.items()),"Overlapping deployment roots are ambiguous")
 return out
class LocalFullProvider:
 """SQLite logical online backup + complete verified file inventory on panel host.

 Files must remain byte/metadata-stable across capture. An optional trusted
 quiesced_check improves consistency; if supplied it must confirm both ends.
 Root labels and outside paths must be explicitly configured by installer.
 """
 def __init__(self,database,roots,required_root_names,*,deployment="binary",remote_node_state="central-only",
              quiesced_check=None,required_tables=CORE_TABLES,env_file=None,required_paths=(),max_bytes=MAX_BYTES):
  self.database=_path_no_symlink_final(database)
  _require(self.database.is_file(),"SQLite database path missing")
  self.roots=_inventory_roots(roots,required_root_names)
  _require(deployment in ("binary","custom"),"Unsupported deployment inventory")
  _require(remote_node_state=="central-only","Remote filesystem requires its own separate backup scope")
  self.required=set(required_root_names);self.deployment=deployment;self.quiesced=quiesced_check
  self.required_tables=set(required_tables);self.max_bytes=max_bytes
  self.env=Path(env_file) if env_file else (self.roots["app"]/".env" if "app" in self.roots else None)
  self.base=self.roots.get("app",self.database.parent)
  self.required_paths=tuple(required_paths)
 def build(self,destination):
  dest=Path(destination).resolve()
  _require(not any(_is_below(dest,r) for r in self.roots.values()),"Backup storage cannot be inside captured roots")
  if self.quiesced:_require(self.quiesced() is True,"Panel maintenance/quiesce check failed")
  optional_absences=_check_env(self.env,self.roots,self.base)
  optional_absences.extend(_check_service_units(self.roots,self.base))
  for p in self.required_paths:_check_path_coverage(str(p),self.roots,self.base)
  skips={self.database,*[Path(str(self.database)+suffix) for suffix in ("-wal","-shm","-journal")]}
  db_meta=_metadata(self.database,self.database.stat())
  with tempfile.TemporaryDirectory(prefix="rb-db-",dir=dest.parent) as tmp:
   td=Path(tmp);td.chmod(0o700);snap=td/"db.sqlite3"
   first,objects,fs_bytes,files=_snapshot_inventory(self.roots,skips,self.max_bytes)
   source=sqlite3.connect(self.database.as_uri()+"?mode=ro",uri=True,timeout=10)
   copy=sqlite3.connect(snap)
   started=time.monotonic()
   def progress(status,remaining,total):
    if time.monotonic()-started>600:raise BackupError("SQLite snapshot exceeded time bound")
   try:
    source.backup(copy,pages=512,sleep=.05,progress=progress);copy.commit()
    copy.execute("PRAGMA journal_mode=DELETE")
   finally:copy.close();source.close()
   os.chmod(snap,0o600)
   info=_sqlite_info(snap,self.required_tables)
   _check_db_refs(snap,self.roots,self.base)
   if "XRAY_JSON" in optional_absences:
    # Only the known obsolete on-disk fallback may be absent, and only if DB-backed
    # Xray configuration exists in the consistent snapshot.
    check=sqlite3.connect(snap.resolve().as_uri()+"?mode=ro",uri=True)
    try:
     configs=[r[0] for r in check.execute("SELECT data FROM xray_config WHERE data IS NOT NULL")]
     _require(configs and all(isinstance(json.loads(x),dict) for x in configs),"Absent XRAY_JSON fallback and no valid database-backed Xray configuration")
    finally:check.close()
   dbsize=snap.stat().st_size
   _require(fs_bytes+dbsize<=self.max_bytes,"Database and files exceed configured backup size bound")
   manifest={"format":FORMAT,"version":1,"created_at":_stamp(),"deployment":self.deployment,
    "database":{"backend":"sqlite","payload":"database.sqlite3","size":dbsize,"sha256":_sha(snap),
                "source_path":str(self.database),"metadata":db_meta,"required_tables":sorted(self.required_tables),**info},
    "roots":{k:str(v) for k,v in sorted(self.roots.items())},"required_roots":sorted(self.required),"entries":first,
    "coverage":{"scope":"complete-declared-panel-host-inventory","consistency":"quiesced" if self.quiesced else "sqlite-native-consistent-files-verified-stable",
     "remote_node_files":"not-included; central node settings/configs and recorded history are in database",
     "external_dependencies":"reviewed absolute env/config references; OS packages, remote systems and undelivered node samples separate",
     "logical_database_excludes":["raw SQLite database and WAL/SHM/journal, represented by consistent SQLite payload"],
     "optional_legacy_absences":optional_absences,"files":files,"file_bytes":fs_bytes}}
   _write_archive(dest,manifest,objects,snap)
   second,_,_,_=_snapshot_inventory(self.roots,skips,self.max_bytes)
   # A read-only SQLite connection may create and remove WAL/SHM sidecars
   # (which are deliberately represented by the logical DB snapshot). Only the
   # exact DB parent directory's mtime is mutable because of that operation.
   # All entry names, file digests/types, link targets and other metadata must
   # still match; a new/missing non-sidecar file is never ignored.
   def stable(rows):
    out=[]
    for row in rows:
     copy=dict(row)
     if row["kind"]=="directory" and self.roots[row["root"]]/row["rel"]==self.database.parent:
      copy.pop("mtime_ns",None)
     out.append(copy)
    return out
   _require(stable(first)==stable(second),"Required local files changed during backup; retry")
   if self.quiesced:_require(self.quiesced() is True,"Panel resumed before full snapshot completed")
   return manifest

class _NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*a,**kw):return None
class NativeFullProvider:
 """Native full export is validated, but remote-only completeness is not asserted.

 The native service silently skips symlinks/external roots. Integrators must
 supply LocalFullProvider for complete SQLite panel-host inventory. For MySQL,
 native full exports can be archived as explicitly partial native artifacts by
 a separate operator; they are not accepted as these complete snapshots.
 """
 def __init__(self,origin,token_getter,*,required_native_roots=("etc_rebecca","var_lib_rebecca","rebecca_env"),
              supplemental_roots=None,allow_loopback_http=False,max_bytes=MAX_BYTES,**kwargs):
  u=urllib.parse.urlsplit(origin)
  loop=u.hostname in ("127.0.0.1","::1","localhost")
  _require(u.scheme=="https" or (allow_loopback_http and loop and u.scheme=="http"),"Native backup requires HTTPS or explicitly enabled loopback HTTP")
  _require(u.hostname and not u.username and not u.password and u.path in ("","/") and not u.query and not u.fragment,"Native origin must be an origin only")
  self.origin=origin.rstrip("/");self.token_getter=token_getter;self.max_bytes=max_bytes
  self.required_native_roots=set(required_native_roots);self.supplemental_roots=supplemental_roots
 def fetch_native_full(self,destination):
  token=self.token_getter()
  _require(isinstance(token,str) and 0<len(token)<=8192 and not any(i in token for i in "\r\n"),"Native backup authorization unavailable")
  req=urllib.request.Request(self.origin+"/api/settings/backup/export?scope=full",headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.rebecca.backup"})
  opener=urllib.request.build_opener(_NoRedirect,urllib.request.ProxyHandler({}))
  try:
   with opener.open(req,timeout=120) as response:
    _require(response.status==200,"Native full backup failed")
    with Path(destination).open("xb") as f:
     os.fchmod(f.fileno(),0o600);n=0
     for b in iter(lambda:response.read(1<<20),b""):
      n+=len(b);_require(n<=self.max_bytes,"Native archive exceeds bound");f.write(b)
     f.flush();os.fsync(f.fileno())
  except (OSError,urllib.error.URLError) as e:raise BackupError("Native full backup request failed") from e
  return validate_native_full(destination,self.required_native_roots,self.max_bytes)
 def build(self,destination):
  raise BackupError("Native full archive alone cannot prove all external files/symlinks are present; configure LocalFullProvider or a reviewed logical-dump+local inventory adapter")

def validate_native_full(path,required_roots,max_bytes=MAX_BYTES):
 """Strict structural coverage check of native .rbbackup, not full restore readiness."""
 with tarfile.open(path,"r:gz") as a:
  seen=set();total=0;manifest=None;roots=set()
  for i,t in enumerate(a):
   _require(i<MAX_ENTRIES and t.name not in seen and _safe_rel(t.name) and t.name,"Unsafe native archive member")
   seen.add(t.name);_require(t.isfile() or t.isdir(),"Unsupported native archive member")
   total+=t.size;_require(total<=max_bytes,"Native extraction size bound exceeded")
   if t.name=="manifest.json":
    _require(t.isfile() and t.size<=1<<20,"Invalid native manifest");manifest=json.load(a.extractfile(t))
   if t.name.startswith("files/"):
    parts=PurePosixPath(t.name).parts
    if len(parts)>=2:roots.add(parts[1])
  _require(manifest and manifest.get("format")=="rebecca-backup" and manifest.get("version")==1 and manifest.get("scope")=="full","Not a native full backup")
  d=manifest.get("database",{})
  _require((d.get("payload"),d.get("payload_type")) in (("database.sqlite3","sqlite-file"),("database.sql","mysql-dump")) and d.get("payload") in seen,"Missing logical database payload")
  _require(set(required_roots)<=roots,"Native full archive omits a required root")
  return {"native_full":True,"roots":sorted(roots),"database_backend":d.get("url_dialect"),"complete":False,"reason":"native archive omits unverified external paths and symlinks"}

def _validate_metadata(m):
 _require(isinstance(m,dict),"Invalid file metadata")
 _require(all(type(m.get(k)) is int and m[k]>=0 for k in ("mode","uid","gid","mtime_ns")) and m["mode"]<=0o7777,"Invalid POSIX metadata")
 xa=m.get("xattrs",{})
 _require(isinstance(xa,dict) and len(xa)<=1024,"Invalid extended attribute metadata")
 for k,v in xa.items():
  _require(isinstance(k,str) and len(k)<=1024 and isinstance(v,str) and len(v)<=2<<20,"Invalid extended attribute")
  try:base64.b64decode(v,validate=True)
  except Exception as e:raise BackupError("Malformed extended attribute") from e
def _manifest_shape(m):
 _require(isinstance(m,dict) and m.get("format")==FORMAT and m.get("version")==1,"Unknown full backup format")
 _parse(m["created_at"])
 roots=m.get("roots",{});entries=m.get("entries",[]);required=m.get("required_roots",[])
 _require(isinstance(roots,dict) and roots and isinstance(entries,list) and 0<len(entries)<=MAX_ENTRIES and required and set(required)<=set(roots),"Incomplete root inventory")
 _require(all(SAFE_LABEL.fullmatch(k) and isinstance(v,str) and Path(v).is_absolute() for k,v in roots.items()),"Invalid root manifest")
 for n,p in roots.items():
  _require(p!="/" and not any(m!=n and (_is_below(p,q) or _is_below(q,p)) for m,q in roots.items()),"Ambiguous source roots")
 d=m.get("database",{})
 _require(d.get("backend") in ("sqlite","mysql","mariadb") and d.get("payload") in ("database.sqlite3","database.sql"),"Unsupported database payload")
 _require((d["backend"]=="sqlite")== (d["payload"]=="database.sqlite3"),"Database type/payload mismatch")
 _require(type(d.get("size")) is int and d["size"]>0 and HASH.fullmatch(d.get("sha256","")),"Invalid database digest")
 if d["backend"]=="sqlite":_validate_metadata(d["metadata"]);_require(Path(d["source_path"]).is_absolute(),"Invalid source database path")
 if d["backend"]=="mysql" and d.get("restore_verification")=="isolated-reimport":
  _require(isinstance(d.get("source_schema"),str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}",d["source_schema"]),"Invalid MySQL schema")
  _require(all(HASH.fullmatch(d.get(k,"")) for k in ("data_sha256","schema_sha256")),"Invalid MySQL fingerprint")
  counts=d.get("table_rows",{});names=d.get("table_names",[])
  _require(isinstance(counts,dict) and isinstance(names,list) and names==sorted(set(names)) and set(counts)==set(names) and CORE_TABLES<=set(names),"Incomplete MySQL table inventory")
  _require(all(type(v) is int and v>=0 for v in counts.values()) and sum(counts.values())==d.get("rows") and len(names)==d.get("tables") and counts["nodes"]==d.get("remote_nodes"),"Invalid MySQL coverage counts")
  _require(all(isinstance(d.get(k),str) and re.fullmatch(r"[A-Za-z0-9_]+",d[k]) for k in ("charset","collation")),"Invalid MySQL schema character settings")
 expected={};seen={};files=0;total=0
 for e in entries:
  _require(isinstance(e,dict) and e.get("root") in roots and isinstance(e.get("rel"),str) and _safe_rel(e["rel"]),"Unsafe file manifest path")
  _validate_metadata(e)
  key=(e["root"],e["rel"]);_require(key not in seen,"Duplicate filesystem path");seen[key]=e
  kind=e.get("kind")
  if kind=="file":
   _require(type(e.get("size")) is int and e["size"]>=0 and HASH.fullmatch(e.get("sha256","")),"Invalid object digest")
   h=e["sha256"];_require(h not in expected or expected[h]==e["size"],"Conflicting object size")
   expected[h]=e["size"];files+=1;total+=e["size"]
  elif kind=="symlink":
   _require(isinstance(e.get("link"),str) and "\x00" not in e["link"] and e.get("target_root") in roots and _safe_rel(e.get("target_rel","")),"Invalid symlink target metadata")
  else:_require(kind=="directory","Unexpected filesystem object")
 for n in roots:_require((n,"") in seen,"Missing root entry")
 for key,e in seen.items():
  rt,rel=key
  if rel:
   parent=str(PurePosixPath(rel).parent)
   _require((rt,"" if parent=="." else parent) in seen and seen[(rt,"" if parent=="." else parent)]["kind"]=="directory","File manifest parent is not a directory")
  if e["kind"]=="symlink":
   ref=(e["target_root"],e["target_rel"]);_require(ref in seen and seen[ref]["kind"]!="symlink","Symlink target absent")
  if "hardlink_to" in e:
   ref=tuple(e["hardlink_to"]);_require(len(ref)==2 and ref!=key and ref in seen and seen[ref]["kind"]=="file" and "hardlink_to" not in seen[ref] and seen[ref]["sha256"]==e["sha256"],"Invalid hard-link reference")
 c=m.get("coverage",{})
 _require(c.get("scope")=="complete-declared-panel-host-inventory" and c.get("files")==files and c.get("file_bytes")==total,"Incomplete coverage manifest")
 return d,expected,total
def _read_manifest_member(tar):
 first=tar.next()
 _require(first is not None and first.name=="manifest.json" and first.isfile() and first.size<=MAX_MANIFEST,"Missing or oversized full backup manifest")
 try:m=json.load(tar.extractfile(first))
 except Exception as e:raise BackupError("Invalid manifest JSON") from e
 d,objects,total=_manifest_shape(m)
 return m,d,objects,total
def _verify_full(path,max_bytes=MAX_BYTES):
 """Verify every archive object, DB payload and declared manifest without extraction."""
 try:
  with tempfile.TemporaryDirectory(prefix="rb-verify-") as td0:
   td=Path(td0);td.chmod(0o700)
   with tarfile.open(path,"r:gz") as a:
    m,d,objects,total=_read_manifest_member(a)
    _require(total+d["size"]<=max_bytes,"Uncompressed backup exceeds size bound")
    expected={d["payload"]:(d["sha256"],d["size"]),**{"objects/"+h:(h,n) for h,n in objects.items()}}
    count=0;dbfile=td/d["payload"]
    while (t:=a.next()) is not None:
     count+=1
     _require(count<=MAX_ENTRIES+1 and t.isfile() and t.name in expected,"Unexpected or duplicate archive payload")
     h,n=expected.pop(t.name);_require(t.size==n,"Payload length mismatch")
     calc=hashlib.sha256();seen=0
     with a.extractfile(t) as f:
      if t.name==d["payload"]:
       with dbfile.open("xb") as out:
        os.chmod(dbfile,0o600)
        for b in iter(lambda:f.read(1<<20),b""):seen+=len(b);calc.update(b);out.write(b)
      else:
       for b in iter(lambda:f.read(1<<20),b""):seen+=len(b);calc.update(b)
     _require(seen==n and calc.hexdigest()==h,"Backup object digest failed")
    _require(not expected,"Required payload missing")
   if d["backend"]=="sqlite":
    info=_sqlite_info(dbfile,set(d.get("required_tables",[]))|CORE_TABLES)
    _require(all(info.get(k)==d.get(k) for k in ("tables","table_names","rows","schema_sha256","remote_nodes")),"SQLite coverage counts changed")
   else:
    if d["backend"]=="mysql" and d.get("restore_verification")=="isolated-reimport":
     from backup_mysql import insert_digest
     _require(insert_digest(dbfile)==d["data_sha256"],"MySQL data statement digest mismatch")
    # Logical dump structural validation; isolated DB reimport verifies semantics.
    with dbfile.open("rb") as f:sample=f.read(min(1<<20,dbfile.stat().st_size))
    _require(b"CREATE TABLE" in sample or b"MySQL dump" in sample or b"MariaDB dump" in sample,"Unrecognized logical SQL payload")
  return m
 except BackupError:raise
 except (OSError,ValueError,TypeError,KeyError,sqlite3.Error,tarfile.TarError,EOFError) as e:
  raise BackupError("Archive verification failed") from e

def _summary(backup_id,m,archive_bytes,trigger):
 d=m["database"];c=m["coverage"]
 return {"id":backup_id,"created_at":m["created_at"],"trigger":trigger,"bytes":archive_bytes,
  "database_backend":d["backend"],"database_tables":d.get("tables"),"database_rows":d.get("rows"),
  "root_count":len(m["roots"]),"roots":sorted(m["roots"]),"files":c["files"],"file_bytes":c["file_bytes"],
  "coverage":c["scope"],"consistency":c["consistency"],"remote_nodes":d.get("remote_nodes"),
  "remote_node_files":c["remote_node_files"],"optional_legacy_absences":c.get("optional_legacy_absences",[]),"verified":True,
  "logical_restore_verified":d.get("restore_verification")=="isolated-reimport"}
class BackupStore:
 def __init__(self,root,max_bytes=MAX_BYTES):
  self.root=_private_dir(root);self.max_bytes=max_bytes
  self.schedule_file=self.root/"schedule.json";self.lockfile=self.root/".lock"
  self._thread=threading.RLock()
 @contextlib.contextmanager
 def _locked(self,blocking=True):
  with self._thread:
   flags=os.O_CREAT|os.O_RDWR
   if hasattr(os,"O_NOFOLLOW"):flags|=os.O_NOFOLLOW
   fd=os.open(self.lockfile,flags,0o600)
   try:
    os.fchmod(fd,0o600)
    try:fcntl.flock(fd,fcntl.LOCK_EX|(0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:yield False;return
    try:yield True
    finally:fcntl.flock(fd,fcntl.LOCK_UN)
   finally:os.close(fd)
 def _state(self):
  default={"enabled":False,"interval_minutes":1440,"retention":7,"last_success_at":None,"last_attempt_at":None,"last_error":None}
  if not self.schedule_file.exists():return default
  _require(not self.schedule_file.is_symlink() and self.schedule_file.stat().st_size<=16384,"Invalid schedule state")
  try:s=json.loads(self.schedule_file.read_text())
  except Exception as e:raise BackupError("Schedule state unreadable") from e
  _require(isinstance(s,dict),"Schedule state invalid")
  x={**default,**s}
  self._validate_schedule(x["enabled"],x["interval_minutes"],x["retention"])
  for k in ("last_success_at","last_attempt_at"):
   if x[k] is not None:_parse(x[k])
  return x
 @staticmethod
 def _validate_schedule(enabled,interval_minutes,retention):
  _require(type(enabled) is bool and type(interval_minutes) is int and 15<=interval_minutes<=10080 and type(retention) is int and 1<=retention<=365,"Schedule interval must be 15–10080 minutes; retention 1–365")
 def configure_schedule(self,enabled,interval_minutes,retention):
  self._validate_schedule(enabled,interval_minutes,retention)
  with self._locked():
   s=self._state();s.update(enabled=enabled,interval_minutes=interval_minutes,retention=retention)
   _atomic_json(self.schedule_file,s)
   return self._status(s)
 def _status(self,s):
  result=dict(s)
  due=self._due_at(s)
  result["next_run_at"]=_stamp(due) if due else None
  result["retention_scope"]="scheduled backups only; manual backups are never auto-deleted"
  return result
 def schedule_status(self):
  with self._locked():return self._status(self._state())
 @staticmethod
 def _due_at(s):
  if not s["enabled"]:return None
  now=dt.datetime.now(dt.timezone.utc)
  if s["last_success_at"] is None:due=now
  else:due=_parse(s["last_success_at"])+dt.timedelta(minutes=s["interval_minutes"])
  if s["last_attempt_at"] and (not s["last_success_at"] or s["last_attempt_at"]>s["last_success_at"]):
   due=max(due,_parse(s["last_attempt_at"])+dt.timedelta(minutes=5))
  return due
 def _path(self,backup_id):
  _require(isinstance(backup_id,str) and SAFE_ID.fullmatch(backup_id),"Invalid backup identifier")
  return self.root/(backup_id+EXT)
 def _side(self,backup_id):return self.root/(backup_id+".json")
 def _load_side(self,backup_id):
  p=self._side(backup_id)
  _require(p.is_file() and not p.is_symlink() and p.stat().st_size<=65536,"Backup metadata missing")
  try:meta=json.loads(p.read_text())
  except Exception as e:raise BackupError("Backup metadata unreadable") from e
  _require(meta.get("id")==backup_id and HASH.fullmatch(meta.get("sha256","")),"Backup metadata mismatch")
  return meta
 def list_backups(self):
  with self._locked():
   return self._list()
 def _list(self):
  result=[]
  for p in self.root.glob("rb-*.json"):
   bid=p.stem
   if not SAFE_ID.fullmatch(bid):continue
   try:
    meta=self._load_side(bid);a=self._path(bid)
    if a.is_file() and not a.is_symlink() and a.stat().st_size==meta["bytes"]:
     result.append(dict(meta))
   except BackupError:continue
  return sorted(result,key=lambda r:(r["created_at"],r["id"]),reverse=True)
 def create_backup(self,provider,trigger="manual"):
  _require(trigger in ("manual","scheduled"),"Invalid backup trigger")
  with self._locked():return self._create(provider,trigger)
 def _create(self,provider,trigger):
  bid="rb-"+_utc().strftime("%Y%m%dT%H%M%SZ")+"-"+secrets.token_hex(6)
  dst=self._path(bid);side=self._side(bid)
  with tempfile.TemporaryDirectory(prefix=".capture-",dir=self.root) as td0:
   td=Path(td0);td.chmod(0o700);temp=td/"capture.rbfull"
   try:
    provider.build(temp)
    _require(temp.is_file() and not temp.is_symlink() and temp.stat().st_size<=self.max_bytes,"Capture not a bounded regular archive")
    m=_verify_full(temp,self.max_bytes)
    h=_sha(temp);n=temp.stat().st_size;meta={**_summary(bid,m,n,trigger),"sha256":h}
    _require(not dst.exists() and not side.exists(),"Backup identifier collision")
    os.replace(temp,dst);os.chmod(dst,0o600)
    try:_atomic_json(side,meta)
    except Exception:
     dst.unlink(missing_ok=True);raise
    _fsync_dir(self.root)
   except BackupError:raise
   except Exception as e:raise BackupError("Full backup capture failed") from e
  if trigger=="scheduled":self._prune(self._state()["retention"])
  return dict(meta)
 def _prune(self,retention):
  rows=[r for r in self._list() if r["trigger"]=="scheduled"]
  for r in rows[retention:]:
   # Never remove an unverified/missing artifact as a retention side-effect.
   bid=r["id"];meta=self._load_side(bid);path=self._path(bid)
   if path.is_file() and not path.is_symlink() and _sha(path)==meta["sha256"]:
    path.unlink();self._side(bid).unlink()
  _fsync_dir(self.root)
 def run_due(self,provider,now=None):
  now=_utc(now)
  with self._locked(blocking=False) as acquired:
   if not acquired:return None
   s=self._state()
   if not s["enabled"]:return None
   # Compare against an injected clock in tests; no duplicate scheduled task.
   last=_parse(s["last_success_at"]) if s["last_success_at"] else None
   if last is not None and now<last+dt.timedelta(minutes=s["interval_minutes"]):return None
   attempt=_parse(s["last_attempt_at"]) if s["last_attempt_at"] else None
   if attempt is not None and (last is None or attempt>last) and now<attempt+dt.timedelta(minutes=5):return None
   s["last_attempt_at"]=_stamp(now);_atomic_json(self.schedule_file,s)
   try:
    made=self._create(provider,"scheduled")
   except Exception:
    s["last_error"]="Full backup failed validation or capture; no incomplete archive published";_atomic_json(self.schedule_file,s);raise BackupError(s["last_error"]) from None
   s["last_success_at"]=_stamp(now);s["last_error"]=None;_atomic_json(self.schedule_file,s)
   return made
 def verify(self,backup_id):
  with self._locked():
   m,meta=self._verified(backup_id)
   return {**_summary(backup_id,m,meta["bytes"],meta["trigger"]),"sha256":meta["sha256"]}
 def _verified(self,bid):
  p=self._path(bid);meta=self._load_side(bid)
  _require(p.is_file() and not p.is_symlink() and p.stat().st_size==meta["bytes"] and _sha(p)==meta["sha256"],"Backup file checksum mismatch")
  m=_verify_full(p,self.max_bytes)
  return m,meta
 def register_archive(self,path,expected_sha256):
  """Register a portable outer archive without deploying or overwriting anything."""
  p=Path(path)
  _require(p.is_file() and not p.is_symlink() and isinstance(expected_sha256,str) and HASH.fullmatch(expected_sha256),"Regular archive and externally verified SHA-256 required")
  with self._locked():
   _require(p.stat().st_size<=self.max_bytes and _sha(p)==expected_sha256,"Provided archive checksum mismatch")
   with tempfile.TemporaryDirectory(prefix=".portable-",dir=self.root) as td0:
    td=Path(td0);td.chmod(0o700);temp=td/"archive"
    with p.open("rb") as src,temp.open("xb") as out:
     os.fchmod(out.fileno(),0o600);shutil.copyfileobj(src,out);out.flush();os.fsync(out.fileno())
    _require(_sha(temp)==expected_sha256,"Archive changed during import")
    m=_verify_full(temp,self.max_bytes)
    existing=[r for r in self._list() if r.get("sha256")==expected_sha256]
    if existing:
     self._verified(existing[0]["id"]);return existing[0]
    bid="rb-"+_utc().strftime("%Y%m%dT%H%M%SZ")+"-"+secrets.token_hex(6)
    dst=self._path(bid);meta={**_summary(bid,m,temp.stat().st_size,"manual"),"sha256":expected_sha256}
    os.replace(temp,dst);os.chmod(dst,0o600)
    try:_atomic_json(self._side(bid),meta)
    except Exception:dst.unlink(missing_ok=True);raise
    _fsync_dir(self.root);return meta
 def export_archive(self,backup_id,destination):
  """Write verified portable file locally, never overwrite or transmit."""
  p=Path(destination)
  _require(not p.exists() and not p.is_symlink(),"Portable export destination already exists")
  with self._locked():
   _,meta=self._verified(backup_id)
   created=False
   try:
    with self._path(backup_id).open("rb") as src,p.open("xb") as out:
     created=True;os.fchmod(out.fileno(),0o600);shutil.copyfileobj(src,out);out.flush();os.fsync(out.fileno())
    _require(_sha(p)==meta["sha256"],"Portable export checksum mismatch")
   except Exception:
    if created:p.unlink(missing_ok=True)
    raise
   return {"backup_id":backup_id,"sha256":meta["sha256"],"bytes":meta["bytes"]}
 def restore_journals(self):
  with self._locked():
   result=[]
   for p in sorted(self.root.glob("restore-*.json")):
    if p.is_file() and not p.is_symlink() and p.stat().st_size<=1<<20:
     try:j=json.loads(p.read_text())
     except Exception:continue
     if j.get("format")=="rb-restore-journal-v1":result.append(j)
   return result
 def recover_restore(self,journal_id,confirmation,quiesced_check):
  """Explicitly roll back a completed or interrupted multi-root replacement.
  The deterministic journal and sibling names cover even process/power loss.
  Never removes a current tree: it is retained as a rejected sibling.
  """
  _require(isinstance(journal_id,str) and re.fullmatch(r"restore-\d{8}T\d{6}Z-[a-f0-9]{12}",journal_id),"Invalid restore journal ID")
  _require(confirmation=="ROLLBACK "+journal_id,"Explicit rollback confirmation required")
  _require(callable(quiesced_check) and quiesced_check() is True,"Trusted maintenance check must confirm the panel is stopped")
  with self._locked():
   path=self.root/(journal_id+".json")
   _require(path.is_file() and not path.is_symlink() and path.stat().st_size<=1<<20,"Restore journal not available")
   j=json.loads(path.read_text())
   _require(j.get("format")=="rb-restore-journal-v1" and j.get("id")==journal_id,"Invalid restore journal")
   _require("mysql" not in j,"MySQL recovery requires the MySQL provider")
   if j.get("status")=="rolled-back":return {"journal_id":journal_id,"rolled_back":True,"already_complete":True}
   stamp=journal_id.removeprefix("restore-")
   items=j.get("items",[])
   _require(isinstance(items,list) and items,"Restore journal item list absent")
   # Preflight every sibling location before touching one tree.
   for r in items:
    target,rb=Path(r["target"]),Path(r["rollback"])
    rejected=target.with_name(target.name+".rb-recovery-rejected-"+stamp)
    _require(target.is_absolute() and target!=Path("/") and not target.is_symlink() and not rb.is_symlink(),"Unsafe rollback target")
    _require(rb==target.with_name(target.name+".rb-rollback-"+stamp) and not _is_below(target,self.root) and not _is_below(self.root,target),"Unexpected rollback sibling")
    if rb.exists():
     _require(not (target.exists() and rejected.exists()),"Ambiguous recovery target; operator review required")
    else:
     _require(target.exists() and r["state"] in ("pending","moving-original","rollback-restoring","rolled-back"),"Rollback sibling missing or ambiguous; keep services stopped")
   j["status"]="recovering";_atomic_json(path,j)
   for r in reversed(items):
    _require(quiesced_check() is True,"Target resumed during rollback")
    target,rb=Path(r["target"]),Path(r["rollback"])
    rejected=target.with_name(target.name+".rb-recovery-rejected-"+stamp)
    if rb.exists():
     r["state"]="rollback-restoring";_atomic_json(path,j)
     if target.exists():
      os.replace(target,rejected);_fsync_dir(target.parent)
     os.replace(rb,target);_fsync_dir(target.parent)
    r["state"]="rolled-back";_atomic_json(path,j)
   j["status"]="rolled-back";j["rollback_at"]=_stamp();_atomic_json(path,j)
   return {"journal_id":journal_id,"rolled_back":True,"already_complete":False,"restart_required_by_operator":True}
 def prepare_restore(self,backup_id,destination):
  """Private extraction only, no destination deployment mutation."""
  with self._locked():
   m,meta=self._verified(backup_id)
   out=Path(destination)
   _require(not out.is_symlink() and (not out.exists() or (out.is_dir() and not any(out.iterdir()))),"Restore staging directory must be empty")
   out=_private_dir(out)
   try:
    roots={n:out/"roots"/n for n in m["roots"]}
    _private_dir(out/"roots")
    db=out/m["database"]["payload"]
    _extract_staged(self._path(backup_id),m,roots,db,metadata=False)
    _atomic_json(out/"manifest.json",m)
    return {"backup_id":backup_id,"staging_path":str(out),"database_backend":m["database"]["backend"],"roots":len(roots),"ready_for_manual_review":True}
   except Exception:
    shutil.rmtree(out,ignore_errors=True);raise
 def restore_sqlite_offline(self,backup_id,target_db,confirmation,*,quiesced_check=None):
  # Deliberately refuse database-only replacement for a full backup; it can
  # orphan matching certs, secrets, templates and node-control identity files.
  raise BackupError("Full backups must be restored with restore_full_offline, including matching file roots")
 def restore_full_offline(self,backup_id,target_db,target_roots,confirmation,quiesced_check):
  _require(confirmation=="RESTORE "+backup_id,"Explicit restore confirmation is required")
  _require(callable(quiesced_check) and quiesced_check() is True,"Trusted maintenance check must confirm the panel is stopped")
  with self._locked():
   m,meta=self._verified(backup_id)
   _require(m["database"]["backend"]=="sqlite","Automatic full restore currently supports SQLite only; use isolated SQL restore and manual review")
   roots=_inventory_roots(target_roots,set(m["required_roots"]))
   _require(set(roots)==set(m["roots"]),"Restore root mapping does not match backup")
   db=_path_no_symlink_final(target_db)
   _require(db.is_file() and not db.is_symlink(),"Existing offline SQLite target required")
   _require(not any(Path(str(db)+x).exists() for x in ("-wal","-shm","-journal")),"SQLite sidecar present; checkpoint/stop and review before restore")
   # Target mapping is explicit; same topology for a DB nested within a root.
   source_db=Path(m["database"]["source_path"])
   src_nested=[(n,source_db.relative_to(Path(r))) for n,r in m["roots"].items() if _is_below(source_db,Path(r))]
   dest_nested=[(n,db.relative_to(r)) for n,r in roots.items() if _is_below(db,r)]
   _require(src_nested==dest_nested,"Target database placement differs from source inventory")
   stamp=_utc().strftime("%Y%m%dT%H%M%SZ")+"-"+secrets.token_hex(6)
   stages={};rollback={};moved=[];stage_parents=[];journal=None;journal_path=None;keep_stages=False
   try:
    # Stage each root on its destination filesystem, making rename atomic per root.
    for n,r in roots.items():
     _require(not _is_below(self.root,r) and not _is_below(r,self.root),"Restore path overlaps backup storage")
     holder=Path(tempfile.mkdtemp(prefix=".rb-stage-",dir=r.parent));holder.chmod(0o700);stage_parents.append(holder)
     stages[n]=holder/"item"
     rollback[n]=r.with_name(r.name+".rb-rollback-"+stamp)
    if dest_nested:
     n,rel=dest_nested[0];dbstage=stages[n]/rel
    else:
     _require(not _is_below(self.root,db) and not _is_below(db,self.root),"Restore database overlaps backup storage")
     holder=Path(tempfile.mkdtemp(prefix=".rb-stage-",dir=db.parent));holder.chmod(0o700);stage_parents.append(holder)
     dbstage=holder/"db.sqlite3";rollback["__database__"]=db.with_name(db.name+".rb-rollback-"+stamp)
    _extract_staged(self._path(backup_id),m,stages,dbstage,metadata=True,final_roots=roots)
    _require(_sqlite_info(dbstage,set(m["database"]["required_tables"])|CORE_TABLES)["schema_sha256"]==m["database"]["schema_sha256"],"Staged DB integrity mismatch")
    _require(quiesced_check() is True and not any(Path(str(db)+x).exists() for x in ("-wal","-shm","-journal")),"Target resumed before replacement")
    items=[(n,r,stages[n]) for n,r in roots.items()]
    if not dest_nested:items.append(("__database__",db,dbstage))
    journal_id="restore-"+stamp
    journal_path=self.root/(journal_id+".json")
    journal={"format":"rb-restore-journal-v1","id":journal_id,"backup_id":backup_id,"status":"prepared",
             "created_at":_stamp(),"items":[{"label":n,"target":str(target),"staged":str(stage),"rollback":str(rollback[n]),"state":"pending"} for n,target,stage in items]}
    _atomic_json(journal_path,journal)
    for idx,(n,target,stage) in enumerate(items):
     _require(quiesced_check() is True,"Target resumed during replacement")
     rb=rollback[n];_require(not rb.exists() and not rb.is_symlink(),"Rollback target already exists")
     journal["items"][idx]["state"]="moving-original";_atomic_json(journal_path,journal)
     os.replace(target,rb);moved.append((target,rb,False));_fsync_dir(target.parent)
     journal["items"][idx]["state"]="original-moved";_atomic_json(journal_path,journal)
     journal["items"][idx]["state"]="installing";_atomic_json(journal_path,journal)
     os.replace(stage,target);moved[-1]=(target,rb,True);_fsync_dir(target.parent)
     journal["items"][idx]["state"]="installed";_atomic_json(journal_path,journal)
    _require(quiesced_check() is True,"Target resumed before restore validation")
    _require(_sha(db)==m["database"]["sha256"],"Restored SQLite digest mismatch")
    # Verify the restored regular objects without following links.
    for e in m["entries"]:
     p=roots[e["root"]]/e["rel"]
     if e["kind"]=="file":_require(p.is_file() and not p.is_symlink() and _sha(p)==e["sha256"],"Restored file digest mismatch")
     elif e["kind"]=="directory":_require(p.is_dir() and not p.is_symlink(),"Restored directory missing")
     else:_require(p.is_symlink(),"Restored symlink missing")
    journal["status"]="completed";journal["completed_at"]=_stamp();_atomic_json(journal_path,journal)
    return {"backup_id":backup_id,"restored":True,"roots":len(roots),"database_backend":"sqlite",
            "journal_id":journal["id"],"rollback_paths":[str(x) for x in rollback.values()],"restart_required_by_operator":True}
   except Exception as original:
    failures=0
    for target,rb,installed in reversed(moved):
     try:
      if installed:
       rejected=target.with_name(target.name+".rb-rejected-"+stamp)
       os.replace(target,rejected)
      os.replace(rb,target);_fsync_dir(target.parent)
     except OSError:failures+=1
    if journal is not None:
     journal["status"]="rollback-incomplete" if failures else "rolled-back"
     journal["failed_at"]=_stamp()
     try:_atomic_json(journal_path,journal)
     except OSError:failures+=1
    if failures:
     keep_stages=True
     raise BackupError("Restore failed; rollback incomplete. Keep service stopped and recover retained journal paths") from original
    if isinstance(original,BackupError):raise original
    raise BackupError("Restore failed; prior deployment restored from rollback") from original
   finally:
    if not keep_stages:
     for holder in stage_parents:shutil.rmtree(holder,ignore_errors=True)
class BackupScheduler:
 def __init__(self,store,provider,poll_seconds=30):
  self.store=store;self.provider=provider;self.poll_seconds=max(5,int(poll_seconds));self.stop_event=threading.Event();self.thread=None
 def start(self):
  if self.thread and self.thread.is_alive():return
  self.stop_event.clear()
  def work():
   while not self.stop_event.is_set():
    try:self.store.run_due(self.provider)
    except BackupError:pass # status file has sanitized failure; never log secret paths/tokens
    self.stop_event.wait(self.poll_seconds)
  self.thread=threading.Thread(target=work,daemon=True,name="rebecca-backup-scheduler");self.thread.start()
 def stop(self):self.stop_event.set()

def _restore_metadata(path,m,symlink=False):
 p=Path(path)
 if hasattr(os,"chown"):
  st=p.lstat()
  if (st.st_uid,st.st_gid)!=(m["uid"],m["gid"]):
   os.chown(p,m["uid"],m["gid"],follow_symlinks=False)
 if not symlink:os.chmod(p,m["mode"])
 if m.get("xattrs"):
  _require(hasattr(os,"setxattr"),"Target filesystem cannot preserve captured extended attributes")
  for key,val in m["xattrs"].items():os.setxattr(p,key,base64.b64decode(val),follow_symlinks=False)
 os.utime(p,ns=(m["mtime_ns"],m["mtime_ns"]),follow_symlinks=False)
 st=p.lstat()
 _require((st.st_uid,st.st_gid,stat.S_IMODE(st.st_mode))==(m["uid"],m["gid"],m["mode"]),"Target ownership or permissions could not be preserved")
 _require(_xattrs(p)==m.get("xattrs",{}),"Target extended attributes differ")
 _require(st.st_mtime_ns==m["mtime_ns"],"Target timestamp precision cannot preserve original metadata")
def _extract_staged(archive,m,roots,db,metadata=False,final_roots=None):
 """Reconstruct only manifest-authorized paths. Tar members are never extracted directly."""
 d,expected,_=_manifest_shape(m)
 roots={k:Path(v) for k,v in roots.items()}
 final_roots={k:Path(v) for k,v in final_roots.items()} if final_roots else roots
 entries=m["entries"]
 directories=sorted((e for e in entries if e["kind"]=="directory"),key=lambda e:(e["root"],len(PurePosixPath(e["rel"]).parts),e["rel"]))
 def dest(e):return roots[e["root"]]/e["rel"]
 # In a directory restore, every regular child has a manifest directory parent.
 for e in directories:
  p=dest(e);p.mkdir(mode=0o700,parents=False,exist_ok=False)
 db=Path(db);db.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 with tempfile.TemporaryDirectory(prefix="rb-objects-") as td0:
  td=Path(td0);td.chmod(0o700)
  with tarfile.open(archive,"r:gz") as a:
   actual,_,_,_=_read_manifest_member(a);_require(actual==m,"Manifest changed after validation")
   members={d["payload"]:(d["sha256"],d["size"]),**{"objects/"+h:(h,n) for h,n in expected.items()}}
   while (t:=a.next()) is not None:
    _require(t.isfile() and t.name in members,"Unexpected archive object during restore staging")
    h,n=members.pop(t.name);_require(t.size==n,"Payload changed during restore staging")
    out=db if t.name==d["payload"] else td/h
    calc=hashlib.sha256();count=0
    with a.extractfile(t) as f,out.open("xb") as wr:
     os.fchmod(wr.fileno(),0o600)
     for b in iter(lambda:f.read(1<<20),b""):wr.write(b);calc.update(b);count+=len(b)
     wr.flush();os.fsync(wr.fileno())
    _require(count==n and calc.hexdigest()==h,"Staged payload digest mismatch")
   _require(not members,"Missing staged payload")
  for e in entries:
   if e["kind"]!="file" or "hardlink_to" in e:continue
   p=dest(e)
   with (td/e["sha256"]).open("rb") as f,p.open("xb") as out:
    os.fchmod(out.fileno(),0o600);shutil.copyfileobj(f,out);out.flush();os.fsync(out.fileno())
  for e in entries:
   if "hardlink_to" not in e:continue
   a,b=e["hardlink_to"]
   os.link(roots[a]/b,dest(e))
 for e in entries:
  if e["kind"]!="symlink":continue
  # Use equivalent link targets in the explicitly reviewed restored layout.
  dst_target=final_roots[e["target_root"]]/e["target_rel"]
  source_same=all(Path(m["roots"][n])==final_roots[n] for n in roots)
  if source_same:link=e["link"]
  elif os.path.isabs(e["link"]):link=str(dst_target)
  else:link=os.path.relpath(dst_target,(final_roots[e["root"]]/e["rel"]).parent)
  os.symlink(link,dest(e))
 if metadata:
  if d["backend"]=="sqlite":_restore_metadata(db,d["metadata"])
  for e in entries:
   if e["kind"]!="directory":_restore_metadata(dest(e),e,e["kind"]=="symlink")
  for e in reversed(directories):_restore_metadata(dest(e),e)
 _require(_sha(db)==d["sha256"],"Staged database content mismatch")
