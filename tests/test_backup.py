import os,sqlite3,tempfile,unittest,datetime as dt,stat,tarfile,io,json,contextlib
from pathlib import Path
from unittest import mock
import backup

class FullBackupTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory()
  self.base=Path(self.tmp.name).resolve()
  self.source=self.base/"source";self.source.mkdir()
  self.roots=self.fixture(self.source)
  self.db=self.roots["data"]/"db.sqlite3"
  self.store=backup.BackupStore(self.base/"private")
 def tearDown(self):
  self.tmp.cleanup()
 def fixture(self,root):
  root.mkdir(exist_ok=True)
  roots={n:root/n for n in ("app","data","config","certs")}
  for p in roots.values():p.mkdir()
  roots["unit"]=root/"rebecca.service";roots["unit"].write_text("[Service]\nWorkingDirectory="+str(roots["app"])+"\n")
  (roots["data"]/"node-proxy.key").write_bytes(b"synthetic-key")
  (roots["app"]/"template.html").write_text("<html>fixture</html>")
  (roots["config"]/"config.json").write_text('{"fixture":true}')
  (roots["certs"]/"cert.pem").write_bytes(b"synthetic-certificate")
  (roots["certs"]/"key.pem").write_bytes(b"synthetic-private-key")
  os.chmod(roots["certs"]/"key.pem",0o600)
  os.symlink("../certs/cert.pem",roots["config"]/"cert-link.pem")
  os.link(roots["app"]/"template.html",roots["app"]/"template-copy.html")
  (roots["app"]/".env").write_text(
   "REBECCA_APP_DIR="+str(roots["app"])+"\nREBECCA_DATA_DIR="+str(roots["data"])+"\n"
   "UVICORN_SSL_CERTFILE="+str(roots["config"]/"cert-link.pem")+"\n"
   "UVICORN_SSL_KEYFILE="+str(roots["certs"]/"key.pem")+"\n"
   "XRAY_JSON="+str(roots["data"]/"xray_config.json")+"\n")
  os.chmod(roots["app"]/".env",0o600)
  db=sqlite3.connect(roots["data"]/"db.sqlite3")
  db.executescript("""
  CREATE TABLE users(id INTEGER PRIMARY KEY,credential_key TEXT,used_traffic INTEGER);
  CREATE TABLE admins(id INTEGER PRIMARY KEY,hashed_password TEXT);
  CREATE TABLE nodes(id INTEGER PRIMARY KEY,xray_config TEXT);
  CREATE TABLE node_user_usages(id INTEGER PRIMARY KEY,user_id INTEGER,used_traffic INTEGER);
  CREATE TABLE auth_secrets(id INTEGER PRIMARY KEY,value TEXT);
  CREATE TABLE panel_settings(id INTEGER PRIMARY KEY);
  CREATE TABLE xray_config(id INTEGER PRIMARY KEY,data TEXT);
  INSERT INTO users VALUES(1,'synthetic-credential',12345);
  INSERT INTO admins VALUES(1,'synthetic-admin-hash');
  INSERT INTO nodes VALUES(1,'{"inbounds":[]}');
  INSERT INTO node_user_usages VALUES(1,1,123);
  INSERT INTO auth_secrets VALUES(1,'synthetic-secret');
  INSERT INTO panel_settings VALUES(1);
  INSERT INTO xray_config VALUES(1,'{"inbounds":[]}');
  """)
  db.commit();db.close()
  return roots
 def provider(self,**kw):
  return backup.LocalFullProvider(self.db,self.roots,set(self.roots),**kw)
 def snapshot(self):
  return self.store.create_backup(self.provider())
 def test_capture_verify_and_portable(self):
  m=self.snapshot()
  self.assertEqual(m["database_tables"],7)
  self.assertEqual(m["database_rows"],7)
  self.assertEqual(m["remote_nodes"],1)
  self.assertEqual(m["optional_legacy_absences"],["XRAY_JSON"])
  self.assertEqual(m["root_count"],5)
  self.assertEqual(stat.S_IMODE(self.store.root.stat().st_mode),0o700)
  self.assertEqual(stat.S_IMODE(self.store._path(m["id"]).stat().st_mode),0o600)
  self.assertEqual(self.store.verify(m["id"])["sha256"],m["sha256"])
  out=self.base/"portable.rbfull"
  self.store.export_archive(m["id"],out)
  imported=backup.BackupStore(self.base/"recovered").register_archive(out,m["sha256"])
  self.assertEqual(imported["sha256"],m["sha256"])
  with self.assertRaises(backup.BackupError):self.store.register_archive(out,"0"*64)
  staged=self.store.prepare_restore(m["id"],self.base/"staging")
  self.assertTrue(staged["ready_for_manual_review"])
  db=sqlite3.connect(self.base/"staging"/"database.sqlite3")
  self.assertEqual(db.execute("SELECT used_traffic FROM users").fetchone()[0],12345);db.close()
  self.assertEqual((self.base/"staging"/"roots"/"certs"/"key.pem").read_bytes(),b"synthetic-private-key")
  self.assertTrue((self.base/"staging"/"roots"/"config"/"cert-link.pem").is_symlink())
  self.assertEqual((self.base/"staging"/"roots"/"config"/"cert-link.pem").read_bytes(),b"synthetic-certificate")
 def test_fail_missing_external_references_and_symlink(self):
  (self.roots["app"]/".env").write_text("UVICORN_SSL_KEYFILE=/nonexistent-fixture/key.pem\n")
  with self.assertRaises(backup.BackupError):self.snapshot()
  (self.roots["app"]/".env").write_text("")
  os.symlink("/etc/hosts",self.roots["config"]/"unsafe")
  with self.assertRaises(backup.BackupError):self.snapshot()
  self.assertEqual(self.store.list_backups(),[])
 def test_tamper_detected(self):
  m=self.snapshot()
  with self.store._path(m["id"]).open("ab") as f:f.write(b"changed")
  with self.assertRaises(backup.BackupError):self.store.verify(m["id"])
  with self.assertRaises(backup.BackupError):self.store.prepare_restore(m["id"],self.base/"staging")
 def test_schedule_retention(self):
  manual=self.snapshot()
  self.store.configure_schedule(True,15,2)
  now=dt.datetime(2026,1,1,tzinfo=dt.timezone.utc)
  self.assertIsNotNone(self.store.run_due(self.provider(),now))
  self.assertIsNone(self.store.run_due(self.provider(),now+dt.timedelta(minutes=1)))
  self.assertIsNotNone(self.store.run_due(self.provider(),now+dt.timedelta(minutes=15)))
  self.assertIsNotNone(self.store.run_due(self.provider(),now+dt.timedelta(minutes=30)))
  rows=self.store.list_backups()
  self.assertEqual(len([r for r in rows if r["trigger"]=="scheduled"]),2)
  self.assertIn(manual["id"],[r["id"] for r in rows])
 def test_restore_full_offline(self):
  m=self.snapshot()
  target=self.fixture(self.base/"target")
  dbpath=target["data"]/"db.sqlite3"
  with contextlib.closing(sqlite3.connect(dbpath)) as d:d.execute("UPDATE users SET used_traffic=9");d.commit()
  (target["app"]/"template.html").write_text("different")
  with self.assertRaises(backup.BackupError):self.store.restore_full_offline(m["id"],dbpath,target,"wrong",lambda:True)
  with self.assertRaises(backup.BackupError):self.store.restore_full_offline(m["id"],dbpath,target,"RESTORE "+m["id"],lambda:False)
  result=self.store.restore_full_offline(m["id"],dbpath,target,"RESTORE "+m["id"],lambda:True)
  self.assertTrue(result["restored"])
  self.assertEqual(len(result["rollback_paths"]),5)
  with contextlib.closing(sqlite3.connect(dbpath)) as d:self.assertEqual(d.execute("SELECT used_traffic FROM users").fetchone()[0],12345)
  self.assertEqual((target["app"]/"template.html").read_text(),"<html>fixture</html>")
  self.assertEqual(stat.S_IMODE((target["certs"]/"key.pem").stat().st_mode),0o600)
  self.assertEqual((target["app"]/"template.html").stat().st_ino,(target["app"]/"template-copy.html").stat().st_ino)
  self.assertEqual((target["config"]/"cert-link.pem").read_bytes(),b"synthetic-certificate")
  self.assertEqual(self.store.restore_journals()[-1]["status"],"completed")
  for p in result["rollback_paths"]:self.assertTrue(Path(p).exists())
  recovered=self.store.recover_restore(result["journal_id"],"ROLLBACK "+result["journal_id"],lambda:True)
  self.assertTrue(recovered["rolled_back"])
  with contextlib.closing(sqlite3.connect(dbpath)) as d:self.assertEqual(d.execute("SELECT used_traffic FROM users").fetchone()[0],9)
  self.assertEqual((target["app"]/"template.html").read_text(),"different")
 def test_partial_failure_rolls_back(self):
  m=self.snapshot();target=self.fixture(self.base/"target")
  (target["app"]/"template.html").write_text("original")
  expected=(target["app"]/"template.html").read_bytes()
  real_replace=os.replace
  def fail(source,dst):
   if Path(dst)==target["config"] and ".rb-stage-" in str(source):raise OSError("fixture forced rename failure")
   return real_replace(source,dst)
  with mock.patch.object(backup.os,"replace",side_effect=fail):
   with self.assertRaises(backup.BackupError):
    self.store.restore_full_offline(m["id"],target["data"]/"db.sqlite3",target,"RESTORE "+m["id"],lambda:True)
  self.assertEqual((target["app"]/"template.html").read_bytes(),expected)
  self.assertEqual(self.store.restore_journals()[-1]["status"],"rolled-back")
 def test_sqlite_sidecar_directory_mtime_only_is_allowed(self):
  real=backup._snapshot_inventory;calls=0
  def sidecar_mtime(*args,**kw):
   nonlocal calls
   calls+=1
   if calls==2:
    # Mimic SQLite opening/removing a transient sidecar after first inventory.
    fd=self.db.parent/"db.sqlite3-shm";fd.write_bytes(b"fixture");fd.unlink()
   return real(*args,**kw)
  with mock.patch.object(backup,"_snapshot_inventory",side_effect=sidecar_mtime):
   self.assertTrue(self.snapshot()["verified"])
  calls=0
  def unexpected(*args,**kw):
   nonlocal calls
   calls+=1
   if calls==2:(self.db.parent/"unexpected-file").write_bytes(b"changed")
   return real(*args,**kw)
  with mock.patch.object(backup,"_snapshot_inventory",side_effect=unexpected):
   with self.assertRaises(backup.BackupError):self.snapshot()
 def test_source_auth_identity_required(self):
  with contextlib.closing(sqlite3.connect(self.db)) as d:d.execute("DROP TABLE auth_secrets");d.commit()
  with self.assertRaises(backup.BackupError):self.snapshot()

if __name__=="__main__":unittest.main()
