import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from execution.quotes import execution_quote
from nba16 import wait_for_feed
from paper import Ledger
from test_research import T, book, market, pick


class QuoteTiming(unittest.TestCase):
    def setUp(self):
        self.now = T + 5
        self.api = Mock()
        self.trace = []
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.db.close)
        self.ledger.init_account(100)
        self.row, _ = self.ledger.record(pick(), T, market())

    def sleep(self, seconds):
        self.now += seconds

    def execute(self, books):
        self.api.book.side_effect = books
        raw, received = execution_quote(
            self.api, self.row, market(), 5, self.trace, lambda: self.now, self.sleep
        )
        return self.ledger.fill(self.row["id"], market(), raw, received, 5)

    def test_unchanged_depth_with_new_exchange_timestamp_is_valid(self):
        first, second = book(T + 4), book(T + 5)
        result = self.execute([first, second])
        self.assertEqual(result["status"], "filled")
        self.assertEqual(result["fill_at"], T + 6)
        self.assertTrue(self.trace[1]["same_depth"])
        self.assertEqual(self.trace[1]["source"], T + 5)
        self.assertEqual(self.trace[1]["received"], T + 6)
        self.assertEqual(first["timestamp"], str((T + 4) * 1000))

    def test_repeated_old_snapshot_is_never_retimestamped(self):
        old = book(T + 4)
        result = self.execute([old] * 3)
        self.assertEqual(result["reason"], "source quote predates modeled latency")
        self.assertEqual([a["requested"] - T for a in self.trace], [5, 6, 8])
        self.assertEqual({a["source"] for a in self.trace}, {T + 4})
        self.assertEqual(self.ledger.cash(), 100)

    def test_changed_depth_alone_does_not_prove_freshness(self):
        changed = book(T + 4, bids=[dict(price=".48", size="20")])
        self.assertEqual(self.execute([book(T), changed, changed])["status"], "rejected")
        self.assertFalse(self.trace[1]["same_depth"])

    def test_no_retry_after_first_eligible_unfavorable_quote(self):
        wide = book(T + 6, bids=[dict(price=".40", size="50")])
        result = self.execute([book(T), wide, book(T + 7)])
        self.assertIn("spread", result["reason"])
        self.assertEqual(self.api.book.call_count, 2)

    def test_late_retry_cannot_fill(self):
        def fetch(asset):
            if self.api.book.call_count == 1:
                return book(T)
            self.sleep(5)
            return book(T + 11)
        with self.assertRaisesRegex(ValueError, "retry window expired"):
            self.execute(fetch)
        self.assertEqual(self.api.book.call_count, 2)

    def test_wrong_identity_never_retried(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            self.execute([book(T, asset_id="wrong")])
        self.assertEqual(self.api.book.call_count, 1)


class LocalFeedWake(unittest.TestCase):
    def test_only_committed_fresh_payload_wakes_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with closing(sqlite3.connect(root / "nba-feed-v1.sqlite3")) as writer:
                writer.execute("CREATE TABLE calls(at REAL PRIMARY KEY, games TEXT)")
                writer.execute("INSERT INTO calls VALUES(?, '[]')", (T - 121,))
                writer.commit()
                ticks = [0]

                def sleep(seconds):
                    ticks[0] += seconds
                    if ticks[0] == 1:
                        writer.execute("INSERT INTO calls VALUES(?,NULL)", (T,))
                        writer.commit()
                    elif ticks[0] == 2:
                        writer.execute("UPDATE calls SET games='[]' WHERE at=?", (T,))
                    elif ticks[0] == 3:
                        writer.commit()

                wait_for_feed(root, 10, lambda: T + ticks[0], sleep, lambda: ticks[0])
                self.assertEqual(ticks[0], 3)
                self.assertEqual(writer.execute("SELECT count(*) FROM calls").fetchone()[0], 2)
