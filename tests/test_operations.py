import sqlite3
import tempfile
import unittest
from pathlib import Path
from operations import health_report, backup_database
from paper import Ledger
from test_research import T

class OperationsTests(unittest.TestCase):
    def test_fresh_and_stale(self):
        with tempfile.TemporaryDirectory() as d, Ledger(Path(d)/"data.sqlite3") as l:
            l.record_scan(T,T+1,"test","ok",{}, {})
            self.assertEqual(health_report(l,T+60)["scan"]["status"],"healthy")
            self.assertEqual(health_report(l,T+200)["scan"]["status"],"stale_or_missing")
            self.assertEqual(health_report(l,T+60)["stream"]["status"],"stale_or_missing")

    def test_consistent_backup_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d, Ledger(Path(d)/"data.sqlite3") as l:
            l.init_account(100)
            l.record_scan(T,T+1,"test","ok",{}, {})
            path=Path(d)/"backup.sqlite3"
            self.assertEqual(backup_database(l,path)["integrity"],"ok")
            with sqlite3.connect(path) as conn:
                self.assertEqual(conn.execute("select count(*) from scan_runs").fetchone()[0],1)
            with self.assertRaises(FileExistsError): backup_database(l,path)

if __name__=="__main__": unittest.main()
