import hashlib, json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from backup import BackupError
from backup_manager import load_config, ConfigurationError
from backup_mysql import parse_url, ident, cfg_quote, insert_digest, MySQLBackend

class MySQLTests(unittest.TestCase):
    def test_credentials_and_scheme(self):
        x=parse_url("mysql+pymysql://rebecca:qa%40pass@127.0.0.1:3306/rebecca")
        self.assertEqual(x,{"schema":"rebecca","user":"rebecca","password":"qa@pass","port":3306})
        for url in ("mysql://rebecca:pw@other.invalid/rebecca","mysql://root:pw@localhost/rebecca",
            "mysql://u:pw@localhost/mysql","mysql://u:pw@localhost/rbava_stage_x","mysql://u:p%0Aw@localhost/rebecca",
            "mysql://u:pw@localhost/rebecca?local_infile=1"):
            with self.assertRaises((BackupError,ValueError)):parse_url(url)
    def test_ident_and_option_quotes(self):
        self.assertEqual(ident("some-table"),"`some-table`")
        for value in ("bad`sql","x;y","x.y",""):
            with self.assertRaises(BackupError):ident(value)
        self.assertEqual(cfg_quote('a"b'),'"a\\"b"')
        with self.assertRaises(BackupError):cfg_quote("bad\nline")
    def test_digest_bounded_chunks(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"test.sql"
            line=b"INSERT INTO `x` VALUES ('"+b"a"*(2<<20)+b"');\n"
            p.write_bytes(b"CREATE TABLE x;\n"+line+b"SET SESSION x=1;\n")
            self.assertEqual(insert_digest(p),hashlib.sha256(line).hexdigest())
    def test_mysql_config(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);p=root/"cfg";cfg={"deployment":"binary","database_backend":"mysql","database":"rebecca","store":str(root/"store"),
                "service":"rebecca.service","roots":{"data":str(root/"data")},"required_roots":["data"],"remote_node_state":"central-only","env_file":str(root/"env")}
            p.write_text(json.dumps(cfg));p.chmod(0o600);self.assertEqual(load_config(p),cfg)
            cfg["database"]=";drop";p.write_text(json.dumps(cfg))
            with self.assertRaises(ConfigurationError):load_config(p)
    def test_swap_rejects_non_staging_target(self):
        b=object.__new__(MySQLBackend);b.schema="rebecca"
        with self.assertRaises(BackupError):b.swap("rebecca","mysql","rbava_stage_x",["users"],["users"])
    def test_swap_is_one_rename_and_checks_target(self):
        b=object.__new__(MySQLBackend);b.schema="rebecca"
        with patch.object(b,"names",side_effect=[["admins","users"],[],["admins","users"]]),patch.object(b,"quiet") as quiet,patch.object(b,"execute") as execute:
            b.swap("rebecca","rbava_r_x","rbava_s_x",["admins","users"],["admins","users"])
            quiet.assert_called_once_with("rebecca");execute.assert_called_once()
            sql=execute.call_args.args[0]
            self.assertEqual(sql.count("RENAME TABLE"),1)
            self.assertIn("`rebecca`.`admins` TO `rbava_r_x`.`admins`",sql)
            self.assertIn("`rbava_s_x`.`users` TO `rebecca`.`users`",sql)
