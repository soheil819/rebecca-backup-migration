import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backup_manager import ConfigurationError
spec=importlib.util.spec_from_file_location("check_install",Path(__file__).resolve().parents[1]/"backup-addon"/"check-install.py")
check=importlib.util.module_from_spec(spec);spec.loader.exec_module(check)
class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.env=Path(self.temp.name)/".env"
    def test_sqlite_absolute_path(self):
        self.env.write_text('SQLALCHEMY_DATABASE_URL="sqlite:////var/lib/rebecca/db.sqlite3"\n')
        self.assertEqual(check.env_database(self.env,"0"),Path("/var/lib/rebecca/db.sqlite3").resolve())
    def test_remote_mysql_and_relative_rejected(self):
        for value in ("mysql://user:pass@example.invalid/database","sqlite:///relative.db","sqlite:////var/lib/db?mode=ro"):
            self.env.write_text("SQLALCHEMY_DATABASE_URL="+value+"\n")
            with self.assertRaises(ConfigurationError):check.env_database(self.env,"0")
    def test_local_mysql_detected(self):
        self.env.write_text("SQLALCHEMY_DATABASE_URL=mysql+pymysql://rebecca:qa-password@127.0.0.1:3306/rebecca\n")
        self.assertEqual(check.env_database(self.env,"0"),"rebecca")
    def test_ambiguous_path_rejected(self):
        self.env.write_text("SQLALCHEMY_DATABASE_URL=sqlite:////var/lib/db extra\n")
        with self.assertRaises(ConfigurationError):check.env_database(self.env,"0")
    def test_nonstandard_layout_rejected_without_writing(self):
        sample=Path(__file__).resolve().parents[1]/"backup-addon"/"config.example.json"
        with patch.object(check,"prop",return_value="/other"):
            with self.assertRaises(ConfigurationError):
                check.candidate(sample,Path(self.temp.name)/"missing.json",Path(self.temp.name)/"out.json")
        self.assertFalse((Path(self.temp.name)/"out.json").exists())
