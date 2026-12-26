import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from backup_manager import ConfigurationError, load_config, known_service_stopped, all_services_stopped, parser

class BackupManager(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = self.root / 'config.json'
        self.data = self.root/'data'
        self.payload = {'deployment':'binary', 'store':str(self.root/'backups'), 'database':str(self.data/'db.sqlite3'), 'roots':{'data':str(self.data)}, 'required_roots':['data'], 'service':'rebecca.service', 'remote_node_state':'central-only'}

    def write(self):
        self.cfg.write_text(json.dumps(self.payload))
        self.cfg.chmod(0o600)
        return self.cfg

    def test_explicit_config(self):
        self.assertEqual(load_config(self.write()),self.payload)

    def test_store_cannot_nest_in_source(self):
        self.payload['store']=str(self.data/'backups')
        with self.assertRaises(ConfigurationError):load_config(self.write())

    def test_no_root_filesystem(self):
        self.payload['roots']['data'] = '/'
        with self.assertRaises(ConfigurationError):load_config(self.write())

    def test_required_inventory(self):
        self.payload['required_roots']=[]
        with self.assertRaises(ConfigurationError):load_config(self.write())

    def test_config_private(self):
        self.write();self.cfg.chmod(0o644)
        with self.assertRaises(ConfigurationError):load_config(self.cfg)

    def test_systemd_service_is_really_inactive(self):
        with patch('backup_manager.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='LoadState=loaded\nActiveState=inactive\n')):
            self.assertTrue(known_service_stopped('rebecca.service'))
        with patch('backup_manager.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='LoadState=not-found\nActiveState=inactive\n')):
            self.assertFalse(known_service_stopped('rebecca.service'))

    def test_dependent_service_must_also_be_stopped(self):
        self.payload['dependent_services']=['rebecca-ip-proxy.service']
        with patch('backup_manager.known_service_stopped',side_effect=[True,False]):
            self.assertFalse(all_services_stopped(load_config(self.write())))
        with patch('backup_manager.known_service_stopped',side_effect=[True,True]):
            self.assertTrue(all_services_stopped(load_config(self.write())))

    def test_restore_requires_explicit_confirmation(self):
        with self.assertRaises(SystemExit):parser().parse_args(['restore','sample'])
        args=parser().parse_args(['restore','sample','--confirm','RESTORE sample'])
        self.assertEqual(args.confirm,'RESTORE sample')

if __name__ == '__main__':unittest.main()
