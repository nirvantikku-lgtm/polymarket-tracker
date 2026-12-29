import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path

from dashboard import (DashboardHandler, aggregate_status, create_server,
                       default_databases)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _db(self, name, schema_and_rows):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as db:
            schema_and_rows(db)
        return path

    @staticmethod
    def _paper_schema(db):
        db.executescript("""
        CREATE TABLE account(id INTEGER PRIMARY KEY, initial_cash TEXT);
        INSERT INTO account VALUES(1,'100');
        CREATE TABLE signals(status TEXT,fill TEXT,payout TEXT,settled_at REAL);
        INSERT INTO signals VALUES('settled','{"shares":"10","total_cost":"4"}','1',1800000000);
        INSERT INTO signals VALUES('filled','{"shares":"5","total_cost":"3"}',NULL,NULL);
        CREATE TABLE scan_runs(started_at REAL,completed_at REAL,status TEXT,summary TEXT);
        INSERT INTO scan_runs VALUES(1,1800000000,'ok','{}');
        CREATE TABLE forecast_studies(strategy TEXT,created_at REAL,enroll_until REAL,evaluate_at REAL,final_report TEXT);
        INSERT INTO forecast_studies VALUES('test-study',1790000000,1900000000,2000000000,NULL);
        """)

    @staticmethod
    def _smart_schema(db):
        db.executescript("""
        CREATE TABLE wallet_scores(status TEXT,scored_at REAL);
        INSERT INTO wallet_scores VALUES('ranked',1800000000);
        INSERT INTO wallet_scores VALUES('ranked',1800000000);
        INSERT INTO wallet_scores VALUES('insufficient_sample',1800000000);
        CREATE TABLE wallet_scans(completed REAL);
        INSERT INTO wallet_scans VALUES(1800000000);
        """)

    @staticmethod
    def _sports_schema(db):
        db.executescript("""
        CREATE TABLE sports_odds_scans(id INTEGER PRIMARY KEY,completed REAL,summary TEXT);
        INSERT INTO sports_odds_scans VALUES(1,1800000000,'{"status_counts":{"NO_API_KEY":1}}');
        CREATE TABLE edge_signals(status TEXT);
        INSERT INTO edge_signals VALUES('EDGE');
        INSERT INTO edge_signals VALUES('STALE_ODDS');
        INSERT INTO edge_signals VALUES('NO_EDGE');
        """)

    @staticmethod
    def _news_schema(db):
        db.executescript("""
        CREATE TABLE news_research(timestamp TEXT,independent_source_count INTEGER,heuristic_prob REAL,market_resolved_outcome TEXT,decision TEXT);
        INSERT INTO news_research VALUES('2027-01-15T07:00:00+00:00',3,0.61,NULL,'NO_SIGNAL');
        """)

    def test_source_databases_are_opened_read_only_and_unchanged(self):
        path = self._db("paper.sqlite3", self._paper_schema)
        before_stat = path.stat()
        before_bytes = path.read_bytes()
        result = aggregate_status({"paper": path}, now=1800000005)
        self.assertEqual(result["paper"]["status"], "available")
        self.assertEqual(path.read_bytes(), before_bytes)
        after_stat = path.stat()
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 0)  # query_only is connection-local
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("CREATE TABLE should_not_exist(x)")

    def test_missing_corrupt_and_empty_databases_are_nonfatal(self):
        corrupt = self.root / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a sqlite database")
        empty = self.root / "empty.sqlite3"
        sqlite3.connect(empty).close()
        result = aggregate_status({"paper": self.root / "missing.sqlite3",
                                   "sports_odds": corrupt,
                                   "news_agent": empty}, now=1800000000)
        self.assertEqual(result["paper"]["status"], "missing")
        self.assertEqual(result["sports_odds"]["status"], "unavailable")
        self.assertIn(result["news_agent"]["status"], ("unavailable", "available"))
        self.assertEqual(result["mode"], "PAPER_RESEARCH_READ_ONLY")

    def test_stale_timestamp_warning_detection(self):
        old = self._db("smart.db", self._smart_schema)
        new = self._db("fresh.db", self._smart_schema)
        result = aggregate_status({"smart_money": old}, now=1800001000, stale_after=300)
        self.assertEqual(result["smart_money"]["freshness"]["status"], "stale")
        self.assertEqual(result["smart_money"]["ranked"], 2)
        result2 = aggregate_status({"smart_money": new}, now=1800000010, stale_after=300)
        self.assertEqual(result2["smart_money"]["freshness"]["status"], "fresh")

    def test_component_aggregates_include_requested_metrics(self):
        paper = self._db("paper.sqlite3", self._paper_schema)
        sm = self._db("sm.sqlite3", self._smart_schema)
        sports = self._db("sports.sqlite3", self._sports_schema)
        news = self._db("news.sqlite3", self._news_schema)
        result = aggregate_status({"paper": paper, "smart_money": sm,
                                   "sports_odds": sports, "news_agent": news}, now=1800000005)
        p = result["paper"]
        self.assertEqual(p["open_trades"], 1)
        self.assertEqual(p["settled_trades"], 1)
        self.assertEqual(p["realized_pnl"], 6.0)
        self.assertEqual(p["latest_forward_studies"][0]["status"], "enrolling")
        self.assertEqual(result["smart_money"]["ranked"], 2)
        self.assertEqual(result["sports_odds"]["qualifying_edges"], 1)
        self.assertEqual(result["sports_odds"]["gate_rejections"]["STALE_ODDS"], 1)
        self.assertEqual(result["news_agent"]["recent_records"], 1)
        self.assertEqual(result["news_agent"]["source_counts"], [3])

    def test_api_status_json_schema_secret_free_and_server_binds_localhost(self):
        paper = self._db("paper.sqlite3", self._paper_schema)
        server = create_server({"paper": paper}, port=0)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("GET", "/api/status")
            response = conn.getresponse()
            body = response.read().decode()
            self.assertEqual(response.status, 200)
            payload = json.loads(body)
            self.assertIn("generated_at", payload)
            self.assertEqual(payload["mode"], "PAPER_RESEARCH_READ_ONLY")
            self.assertFalse(payload["live_trading"])
            for key in ("paper", "lab", "arb_research", "dip_arb", "smart_money", "sports_odds", "news_agent"):
                self.assertIn(key, payload)
            for forbidden in ("api_key", "ODDS_API_KEY", "NEWS_API_KEY", "token", "secret", "YOUR_KEY"):
                self.assertNotIn(forbidden.lower(), body.lower())
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_default_database_paths_cover_all_modules(self):
        paths = default_databases("/local/research")
        self.assertEqual(set(paths), {"paper", "lab_moderate", "lab_experimental", "lab_control",
                                      "arb_research", "dip_arb", "smart_money", "sports_odds", "news_agent"})
        self.assertEqual(str(paths["dip_arb"]), "/local/research/dip-arb.sqlite3")


if __name__ == "__main__":
    unittest.main()
