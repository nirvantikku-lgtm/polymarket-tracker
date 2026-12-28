import json
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock

from marks import fetch_books_bounded, portfolio, report

T = 1800000000
BOOK = dict(timestamp=T, asset_id="a", market="c", asks=[dict(price=".6", size=10)],
            bids=[dict(price=".4", size=3), dict(price=".5", size=2)])
ROW = dict(event_id="e", asset_id="a", condition_id="c", outcome="Yes",
           fill=json.dumps(dict(shares=5, total_cost=2)), fee_rate=".01",
           status="filled", payout=None)


class Marks(unittest.TestCase):
    def test_depth_fees_and_settlement(self):
        settled = dict(ROW, status="settled", payout="1")
        p = portfolio(D(100), [ROW, settled], {"a": BOOK}, T, {})
        self.assertEqual(p["equity"], D("103.178"))
        self.assertEqual(p["cash"], 101)

    def test_incomplete(self):
        for change in [dict(timestamp=T-31), dict(timestamp=None), dict(timestamp=T+1),
                       dict(market="wrong"), dict(bids=BOOK["bids"][:1]), dict(asks=[])]:
            p = portfolio(D(100), [ROW], {"a": dict(BOOK, **change)}, T, {})
            self.assertIsNone(p["total_roi_pct"])
            self.assertIsNone(p["equity"])
            self.assertEqual(p["unpriced_cost"], 2)

    def test_partial(self):
        p = portfolio(D(100), [ROW, dict(ROW, asset_id="b")], {"a": BOOK}, T, {})
        self.assertEqual(p["priced_only_unrealized"], D(".178"))
        self.assertEqual(p["marked"], 1)
        self.assertIsNone(p["equity"])

    def test_bounded_retry_recovers_and_counts_requests(self):
        api=Mock()
        api.books.side_effect=[TimeoutError("timeout"), {"a":BOOK}]
        waits=[]
        books,errors,calls=fetch_books_bounded(api,["a"],sleep=waits.append,delays=(1,))
        self.assertEqual(books,{"a":BOOK})
        self.assertEqual(errors,{})
        self.assertEqual(calls,2)
        self.assertEqual(waits,[1])

    def test_bounded_retry_reports_sanitized_dns_tls_and_http_causes(self):
        from urllib.error import URLError, HTTPError
        import socket, ssl
        for exc, expected in ((URLError(socket.gaierror("dns private detail")),"DNS resolution failure"),
                              (URLError(ssl.SSLError("tls private detail")),"TLS verification/handshake failure"),
                              (HTTPError("https://host/path?key=secret",429,"limited",{},None),"HTTP 429")):
            api=Mock(); api.books.side_effect=exc
            books,errors,calls=fetch_books_bounded(api,["a"],sleep=lambda _:None,delays=())
            self.assertEqual(books,{})
            self.assertEqual(errors["a"],expected)
            self.assertNotIn("secret",str(errors))
            self.assertEqual(calls,1)

    def test_retry_and_shared_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lab").mkdir()
            for name in ("moderate", "experimental"):
                path = root / "lab" / f"lab-{name}.sqlite3"
                db = sqlite3.connect(path)
                db.executescript("CREATE TABLE account(id,initial_cash); INSERT INTO account VALUES(1,100);"
                                 "CREATE TABLE signals("+",".join(ROW)+");")
                db.execute("INSERT INTO signals VALUES(?,?,?,?,?,?,?,?)", tuple(ROW.values()))
                db.commit()
                db.close()
            api = Mock()
            api.books.side_effect = [{"a": dict(BOOK, timestamp=T-50)}, {"a": BOOK}]
            p = report(root, api, lambda: T, lambda _: None)["portfolios"]
            self.assertEqual(api.books.call_count, 2)
            api.books.assert_called_with(["a"])
            self.assertEqual(p["moderate"]["equity"], D("100.178"))
            self.assertEqual(p["moderate"], p["experimental"])
            self.assertFalse((root / "paper.sqlite3").exists())
