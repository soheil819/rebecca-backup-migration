import base64, json, sqlite3, tempfile, threading, time, unittest, urllib.request, urllib.error
from pathlib import Path
from unittest.mock import patch
from backup_web import Server,Control

class WebTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);r=Path(self.temp.name);d=r/'data';a=r/'app';d.mkdir();a.mkdir();self.db=d/'db.sqlite3';conn=sqlite3.connect(self.db)
  for table in ('users','admins','nodes','node_user_usages','panel_settings','auth_secrets','user_credentials'):
   conn.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, payload TEXT)');conn.execute(f'INSERT INTO {table} VALUES(1,?)',(f'demo-{table}',))
  conn.commit();conn.close();(a/'.env').write_text(f'REBECCA_DATA_DIR={d}\nREBECCA_APP_DIR={a}\n')
  cfg={'store':str(r/'backups'),'database':str(self.db),'deployment':'binary','service':'rebecca.service','roots':{'data':str(d),'app':str(a)},'required_roots':['data','app'],'env_file':str(a/'.env'),'remote_node_state':'central-only'}
  self.password='test-only-password-a-long-random-string';self.control=Control(cfg);self.control.store.create_backup(self.control.provider());self.server=Server(('127.0.0.1',0),self.control,self.password);self.worker=threading.Thread(target=self.server.serve_forever,daemon=True);self.worker.start();self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown);self.base=f'http://127.0.0.1:{self.server.server_port}';self.auth='Basic '+base64.b64encode(('admin:'+self.password).encode()).decode();self.mock=patch('backup_web.active',return_value=True);self.mock.start();self.addCleanup(self.mock.stop)
 def req(self,path,body=None,auth=True,csrf=True,extra=None):
  headers={}
  if auth:headers['Authorization']=self.auth
  if csrf:headers['X-Backup-CSRF']=self.server.csrf
  if isinstance(body,dict):headers['Content-Type']='application/json';body=json.dumps(body).encode()
  headers.update(extra or {});req=urllib.request.Request(self.base+path,data=body,headers=headers)
  try:
   with urllib.request.urlopen(req,timeout=10) as r:return r.status,r.read(),r.headers
  except urllib.error.HTTPError as e:
   with e:return e.code,e.read(),e.headers
 def wait_job(self):
  for _ in range(100):
   code,b,_=self.req('/api/state');self.assertEqual(code,200);d=json.loads(b)
   if not d['busy']:return d
   time.sleep(.025)
  self.fail('Job did not finish')
 def test_auth_and_csrf(self):
  self.assertEqual(self.req('/api/state',auth=False)[0],401);self.assertEqual(self.req('/api/backup',{},csrf=False)[0],403);self.assertEqual(self.req('/api/backup',{},extra={'Origin':'https://other.invalid'})[0],403);self.assertEqual(self.req('/api/state',extra={'Host':'evil.invalid'})[0],403)
  code,b,headers=self.req('/');self.assertEqual(code,200);self.assertIn(self.server.csrf.encode(),b);self.assertNotIn(self.password.encode(),b);self.assertIn("font-src 'self'",headers['Content-Security-Policy'])
  self.assertEqual(self.req('/assets/Vazirmatn.woff2',auth=False)[0],401)
  code,font,headers=self.req('/assets/Vazirmatn.woff2');self.assertEqual(code,200);self.assertEqual(font[:4],b'wOF2');self.assertEqual(headers['Content-Type'],'font/woff2')
 def test_backup_verify_download_upload(self):
  self.assertEqual(self.req('/api/backup',{})[0],202);d=self.wait_job();self.assertEqual(d['job']['state'],'complete');self.assertEqual(len(d['backups']),2);x=d['backups'][0];self.assertEqual(self.req('/api/verify',{'id':x['id']})[0],202);self.assertEqual(self.wait_job()['job']['state'],'complete')
  code,data,headers=self.req('/download/'+x['id']);self.assertEqual(code,200);self.assertEqual(headers['X-Archive-SHA256'],x['sha256']);self.assertEqual(self.req('/api/upload',data,extra={'X-Archive-SHA256':x['sha256'],'Content-Type':'application/octet-stream'})[0],200);self.assertEqual(self.req('/download/../../etc/passwd')[0],400)
 def test_restore_exact_confirmation_and_roundtrip(self):
  x=self.control.store.list_backups()[0];self.assertEqual(self.req('/api/restore',{'id':x['id'],'confirm':'yes'})[0],400)
  c=sqlite3.connect(self.db);c.execute("UPDATE users SET payload='changed'");c.commit();c.close()
  state={'rebecca.service':True,'backup-ava.timer':True}
  def unit(*args):
   if args[0]=='stop':state[args[1]]=False
   if args[0]=='start':state[args[1]]=True
  with patch('backup_web.active',side_effect=lambda u:state.get(u,False)),patch('backup_web.systemctl',side_effect=unit),patch('backup_web.all_services_stopped',side_effect=lambda cfg:not state['rebecca.service']):
   self.assertEqual(self.req('/api/restore',{'id':x['id'],'confirm':'RESTORE '+x['id']})[0],202);res=self.wait_job();self.assertEqual(res['job']['state'],'complete',res['job']);self.assertTrue(state['rebecca.service']);self.assertTrue(state['backup-ava.timer']);c=sqlite3.connect(self.db);v=c.execute('SELECT payload FROM users').fetchone()[0];c.close();self.assertEqual(v,'demo-users')
 def test_schedule(self):
  with patch('backup_web.systemctl') as ctl:
   self.assertEqual(self.req('/api/schedule',{'enabled':True,'interval_minutes':1440,'retention':2})[0],202);d=self.wait_job();self.assertEqual(d['schedule']['retention'],2);ctl.assert_called_with('enable','--now','backup-ava.timer')
if __name__=='__main__':unittest.main()
