import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from dip_arb import DipArbSimulator, DipArbStore, MODEL_VERSION
from test_research import T


def _book(asset, ts, ask, bid, ask_depth="100", bid_depth="100"):
    return {
        "market": "condition-dip",
        "asset_id": asset,
        "timestamp": str(ts * 1000),
        "bids": [{"price": str(bid), "size": str(bid_depth)}],
        "asks": [{"price": str(ask), "size": str(ask_depth)}],
    }


def _snapshot(ts=T + 5, *, market_id="market-dip", yes_ask="0.30", no_ask="0.45",
              yes_bid="0.29", no_bid="0.44", yes_ask_depth="100", no_ask_depth="100",
              yes_bid_depth="100", no_bid_depth="100", ref_yes="0.50", ref_no="0.50",
              iso=True):
    stamp = datetime.fromtimestamp(ts, timezone.utc).isoformat() if iso else ts
    return {
        "timestamp": stamp,
        "market_id": market_id,
        "condition_id": "condition-dip",
        "reference_prices": {"YES": ref_yes, "NO": ref_no},
        "books": {
            "YES": _book("yes-asset", ts, yes_ask, yes_bid, yes_ask_depth, yes_bid_depth),
            "NO": _book("no-asset", ts, no_ask, no_bid, no_ask_depth, no_bid_depth),
        },
    }


class DipArbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DipArbStore(Path(self.tmp.name) / "dip-arb.sqlite3")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def simulator(self, **kwargs):
        defaults = {"starting_cash": 100, "quantity": 10, "dip_threshold": "0.04",
                    "min_pair_edge": "0.01", "fee_bps": 100, "slippage_bps": 50,
                    "leg_timeout_seconds": 5, "max_book_age_seconds": 10,
                    "min_depth_notional": 1}
        defaults.update(kwargs)
        return DipArbSimulator(self.store, **defaults)

    def test_profitable_paired_dip_fill_net_of_fees_and_slippage(self):
        sim = self.simulator()
        event = sim.ingest(_snapshot())
        self.assertEqual(event["leg_status"], "PAIRED_OPEN")
        self.assertIn("paired cost below one", event["trigger_reason"])
        self.assertGreater(D(event["exit_or_settlement_pnl"]), 0)
        self.assertGreater(D(event["fees"]["YES"]), 0)
        self.assertGreater(D(event["slippage"]["YES"]), 0)
        self.assertEqual(sim.metrics()["open_positions"], 1)

    def test_fee_and_slippage_wipe_thin_dip_as_no_signal(self):
        sim = self.simulator(dip_threshold="0.04", min_pair_edge="0.01", fee_bps=150,
                             slippage_bps=100)
        event = sim.ingest(_snapshot(yes_ask="0.48", no_ask="0.50", ref_yes="0.53", ref_no="0.50"))
        self.assertEqual(event["leg_status"], "NO_SIGNAL")
        self.assertIn("neither executable dip nor post-cost pair threshold passed", event["details"]["reason"])

    def test_stale_snapshot_and_out_of_order_snapshot_rejected(self):
        sim = self.simulator()
        first = sim.ingest(_snapshot(T + 5))
        self.assertEqual(first["leg_status"], "PAIRED_OPEN")
        stale = _snapshot(T + 6)
        stale["books"]["YES"]["timestamp"] = str((T - 100) * 1000)
        stale_event = sim.ingest(stale)
        self.assertEqual(stale_event["leg_status"], "NO_SIGNAL")
        self.assertIn("stale", stale_event["details"]["reason"])
        old = sim.ingest(_snapshot(T + 4))
        self.assertEqual(old["leg_status"], "NO_SIGNAL")
        self.assertIn("strictly increasing", old["details"]["reason"])
        invalid_utc = sim.ingest(_snapshot(T + 7, iso=False))
        self.assertEqual(invalid_utc["leg_status"], "NO_SIGNAL")
        self.assertIn("explicit UTC", invalid_utc["details"]["reason"])

    def test_insufficient_executable_depth_rejected(self):
        sim = self.simulator()
        event = sim.ingest(_snapshot(yes_ask_depth="2", no_ask_depth="2"))
        self.assertEqual(event["leg_status"], "NO_SIGNAL")
        self.assertIn("insufficient executable ask depth", event["details"]["reason"])
        self.assertEqual(sim.cash, D("100"))

    def test_one_sided_leg_timeout_stopout_accounting(self):
        sim = self.simulator(min_pair_edge="0.50", leg_timeout_seconds=5)
        first = sim.ingest(_snapshot(yes_ask="0.30", no_ask="0.70", yes_bid="0.29", no_bid="0.69",
                                     ref_yes="0.50", ref_no="0.70"))
        self.assertEqual(first["leg_status"], "LEG_A_OPEN")
        self.assertLess(sim.cash, D("100"))
        next_event = sim.ingest(_snapshot(T + 11, yes_ask="0.31", no_ask="0.70", yes_bid="0.20", no_bid="0.69",
                                          ref_yes="0.50", ref_no="0.70"))
        self.assertEqual(next_event["leg_status"], "UNHEDGED_STOP_OUT")
        self.assertLess(D(next_event["exit_or_settlement_pnl"]), 0)
        metrics = sim.metrics()
        self.assertEqual(metrics["open_positions"], 0)
        self.assertLess(D(metrics["realized_pnl"]), 0)
        self.assertLess(sim.cash, D("100"))

    def test_virtual_cash_prevents_overspending(self):
        sim = self.simulator(starting_cash="5", quantity=10, fee_bps=0, slippage_bps=0,
                             min_pair_edge="0.01")
        event = sim.ingest(_snapshot())
        self.assertEqual(event["leg_status"], "NO_SIGNAL")
        self.assertIn("insufficient virtual cash", event["details"]["reason"])
        self.assertGreaterEqual(sim.cash, 0)
        self.assertEqual(sim.metrics()["locked_collateral"], "0")

    def test_same_snapshot_sequence_replays_deterministically(self):
        snapshots = [_snapshot(T + 5), _snapshot(T + 10)]
        with tempfile.TemporaryDirectory() as directory:
            outcomes = []
            for ix in ("a", "b"):
                store = DipArbStore(Path(directory) / f"{ix}.sqlite3")
                sim = DipArbSimulator(store, starting_cash=100, quantity=10,
                                      fee_bps=100, slippage_bps=50,
                                      min_pair_edge="0.01", max_book_age_seconds=10)
                events = [sim.ingest(s) for s in snapshots]
                outcomes.append((events, sim.metrics()))
                store.close()
            self.assertEqual(outcomes[0], outcomes[1])
            self.assertEqual(outcomes[0][0][0]["model_version"], MODEL_VERSION)

    def test_sqlite_wal_integrity_and_required_event_fields(self):
        sim = self.simulator()
        event = sim.ingest(_snapshot())
        self.assertEqual(self.store.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        columns = {r[1] for r in self.store.db.execute("PRAGMA table_info(dip_arb_events)")}
        self.assertTrue({"timestamp", "market_id", "trigger_reason", "entry_prices", "fees",
                         "slippage", "leg_status", "exit_or_settlement_pnl", "model_version"}.issubset(columns))
        row = self.store.db.execute("SELECT market_id,leg_status,model_version FROM dip_arb_events ORDER BY id LIMIT 1").fetchone()
        self.assertEqual(row[0], "market-dip")
        self.assertEqual(row[1], event["leg_status"])
        self.assertEqual(row[2], MODEL_VERSION)
        self.assertEqual(self.store.integrity_check(), ["ok"])


if __name__ == "__main__":
    unittest.main()
