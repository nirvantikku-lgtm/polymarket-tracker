import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

from smart_money import (
    Journal,
    _discover_candidates,
    estimate_book_copyability,
    report,
    scan,
    score_wallet,
)
from test_research import T, book


def _trade(idx, cond, asset, side, price, size, ts, outcome="Yes", wallet="0xabc"):
    return {
        "id": f"t-{wallet}-{idx}",
        "proxy_wallet": wallet,
        "condition_id": cond,
        "token_id": asset,
        "outcome": outcome,
        "side": side,
        "price": str(price),
        "size": str(size),
        "timestamp": ts,
    }


def _winning_history(wallet="0xwinner", n_conds=6, base_ts=T):
    trades = []
    payouts = {}
    for i in range(n_conds):
        cond = f"0xcond{i}"
        asset = f"asset-{i}"
        trades.append(_trade(f"b{i}", cond, asset, "BUY", "0.40", "100", base_ts - (n_conds - i) * 86400 * 2, wallet=wallet))
        trades.append(_trade(f"s{i}", cond, asset, "SELL", "0.60", "100", base_ts - (n_conds - i) * 86400 * 2 + 3600, wallet=wallet))
        payouts[(asset, cond.lower(), "Yes")] = D("1")
    return trades, payouts


class SmartMoneyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.j = Journal(Path(self.tmp.name) / "smart_money.db")
        self.now = T
        self.api = Mock()

    def tearDown(self):
        self.j.db.close()
        self.tmp.cleanup()

    @patch("main.recent_trades", return_value=[])
    @patch("main.leaderboard")
    def test_discover_candidates_accepts_leaderboard_user_id_and_user_name(self, leaderboard, _recent_trades):
        leaderboard.return_value = [{"user_id": "0x123", "user_name": "Research Wallet"}]

        candidates = _discover_candidates(limit=10)

        self.assertEqual(candidates, [{
            "wallet": "0x123",
            "name": "Research Wallet",
            "source": "leaderboard",
        }])

    def test_insufficient_sample_and_unverified_not_ranked(self):
        few_trades = [_trade(1, "0xc1", "a1", "BUY", "0.40", "10", T - 100),
                      _trade(2, "0xc1", "a1", "SELL", "0.60", "10", T - 50)]
        r = score_wallet("0xfew", few_trades, {}, now=T, min_trades=10, min_conditions=3)
        self.assertEqual(r["status"], "insufficient_sample")
        self.assertIsNone(r["composite_score"])
        self.assertIsNone(r["realized_net_roi"])

        # Enough trades, zero verified settlements or closed sells -> unverified
        open_only = [_trade(i, f"0xc{i}", f"a{i}", "BUY", "0.50", "10", T - i * 60) for i in range(12)]
        r2 = score_wallet("0xopen", open_only, {}, now=T, min_trades=10, min_conditions=3)
        self.assertEqual(r2["status"], "unverified")
        self.assertIsNone(r2["composite_score"])
        self.assertGreater(D(r2["unsettled_notional"]), D("0"))

    def test_fees_reduce_realized_roi(self):
        trades, payouts = _winning_history(n_conds=6, base_ts=T)
        zero_fee = score_wallet("0xw", trades, payouts, now=T, fee_bps=D("0"))
        with_fee = score_wallet("0xw", trades, payouts, now=T, fee_bps=D("100"))
        self.assertEqual(zero_fee["status"], "ranked")
        self.assertEqual(with_fee["status"], "ranked")
        self.assertGreater(D(zero_fee["realized_net_roi"]), D(with_fee["realized_net_roi"]))
        self.assertAlmostEqual(float(zero_fee["realized_net_roi"]), 0.5, places=4)
        self.assertEqual(with_fee["fee_source_counts"], {"assumed_flat": 12})

    def test_shrinkage_penalizes_small_sample(self):
        small_t, small_p = _winning_history(n_conds=3, base_ts=T)
        # Add extra buys/sells so min_trades=10 passes for 3 conditions too
        for i in range(3):
            small_t.append(_trade(f"xb{i}", f"0xcond{i}", f"asset-{i}", "BUY", "0.40", "10", T - 5000 + i * 100))
            small_t.append(_trade(f"xs{i}", f"0xcond{i}", f"asset-{i}", "SELL", "0.60", "10", T - 4900 + i * 100))
        big_t, big_p = _winning_history(n_conds=15, base_ts=T)

        s = score_wallet("0xs", small_t, small_p, now=T, fee_bps=D("0"), min_trades=10, min_conditions=3)
        b = score_wallet("0xb", big_t, big_p, now=T, fee_bps=D("0"), min_trades=10, min_conditions=3)
        self.assertEqual(s["status"], "ranked")
        self.assertEqual(b["status"], "ranked")
        self.assertAlmostEqual(float(s["realized_net_roi"]), float(b["realized_net_roi"]), places=4)
        self.assertGreater(b["confidence"], s["confidence"])
        self.assertGreater(D(b["shrunk_net_roi"]), D(s["shrunk_net_roi"]))
        self.assertGreater(b["composite_score"], s["composite_score"])

    def test_unsettled_and_fractional_payouts_separated(self):
        trades, _ = _winning_history(n_conds=5, base_ts=T)
        # Open unsettled buy
        trades.append(_trade("open1", "0xopen_cond", "open-asset", "BUY", "0.50", "200", T - 600))
        # Fractional payout buy (0.5) should be excluded from binary realized scoring
        trades.append(_trade("frac1", "0xfrac_cond", "frac-asset", "BUY", "0.50", "100", T - 500))
        # Unmatched pre-sample sell (no prior buy)
        trades.append(_trade("pre1", "0xpre_cond", "pre-asset", "SELL", "0.80", "50", T - 400))
        payouts = {("frac-asset", "0xfrac_cond", "Yes"): D("0.5")}

        r = score_wallet("0xmix", trades, payouts, now=T, fee_bps=D("0"), min_trades=10, min_conditions=3)
        self.assertEqual(r["status"], "ranked")
        self.assertEqual(r["realized_condition_count"], 5)
        self.assertEqual(r["unsettled_position_count"], 2)
        self.assertEqual(r["fractional_excluded_count"], 1)
        self.assertEqual(D(r["unsettled_notional"]), D("150"))
        self.assertEqual(D(r["unmatched_sell_shares"]), D("50"))
        self.assertAlmostEqual(float(r["realized_net_roi"]), 0.5, places=4)

    def test_recency_weighting_and_staleness(self):
        # Old winner, recent loser
        trades = []
        for i in range(4):
            trades.append(_trade(f"ob{i}", f"0xold{i}", f"oa{i}", "BUY", "0.40", "50", T - 120 * 86400))
            trades.append(_trade(f"os{i}", f"0xold{i}", f"oa{i}", "SELL", "0.70", "50", T - 119 * 86400))
        for i in range(4):
            trades.append(_trade(f"rb{i}", f"0xrec{i}", f"ra{i}", "BUY", "0.70", "50", T - 2 * 86400))
            trades.append(_trade(f"rs{i}", f"0xrec{i}", f"ra{i}", "SELL", "0.40", "50", T - 1 * 86400))
        r = score_wallet("0xdecay", trades, {}, now=T, fee_bps=D("0"), min_trades=8, min_conditions=4)
        self.assertLess(D(r["recency_weighted_roi"]), D(r["realized_net_roi"]))
        self.assertFalse(r["stale_wallet"])

        stale_t, stale_p = _winning_history(n_conds=5, base_ts=T - 120 * 86400)
        r_stale = score_wallet("0xstale", stale_t, stale_p, now=T, fee_bps=D("0"))
        self.assertTrue(r_stale["stale_wallet"])

    def test_concentration_and_drawdown_penalties(self):
        # Diversified steady wallet vs concentrated wallet with large drawdown
        div_t, div_p = _winning_history(n_conds=6, base_ts=T)
        r_div = score_wallet("0xdiv", div_t, div_p, now=T, fee_bps=D("0"))

        conc_t = []
        for i in range(5):
            conc_t.append(_trade(f"cb{i}", f"0xc{i}", f"ca{i}", "BUY", "0.50", "10", T - 10 * 86400 + i * 3600))
            conc_t.append(_trade(f"cs{i}", f"0xc{i}", f"ca{i}", "SELL", "0.60", "10", T - 10 * 86400 + i * 3600 + 600))
        # One huge losing bet dominating cost basis and creating drawdown
        conc_t.append(_trade("hugeb", "0xhuge", "ha", "BUY", "0.80", "500", T - 86400))
        conc_t.append(_trade("huges", "0xhuge", "ha", "SELL", "0.20", "500", T - 3600))
        r_conc = score_wallet("0xconc", conc_t, {}, now=T, fee_bps=D("0"))

        self.assertGreater(r_conc["hhi_normalized"], r_div["hhi_normalized"])
        self.assertGreater(r_conc["max_drawdown_pct"], r_div["max_drawdown_pct"])
        self.assertGreater(r_div["composite_score"], r_conc["composite_score"])

    def test_copyability_slippage_and_extreme_prices(self):
        deep_book = book(
            T, asset_id="a1", market="0xc1",
            asks=[{"price": "0.50", "size": "200"}],
            bids=[{"price": "0.49", "size": "200"}],
        )
        thin_book = book(
            T, asset_id="a1", market="0xc1",
            asks=[{"price": "0.50", "size": "10"}, {"price": "0.55", "size": "100"}],
            bids=[{"price": "0.49", "size": "200"}],
        )
        good_chk = estimate_book_copyability(deep_book, "a1", "0xc1", T, copy_notional=D("25"))
        bad_chk = estimate_book_copyability(thin_book, "a1", "0xc1", T, copy_notional=D("25"))
        self.assertTrue(good_chk["fillable"])
        self.assertFalse(bad_chk["fillable"])
        self.assertEqual(bad_chk["reason"], "slippage exceeds cap")

        trades, payouts = _winning_history(n_conds=6, base_ts=T)
        r_good = score_wallet("0xg", trades, payouts, now=T, book_checks=[good_chk], latency_seconds=5)
        r_bad = score_wallet("0xb", trades, payouts, now=T, book_checks=[bad_chk], latency_seconds=60)
        self.assertGreater(r_good["copyability_score"], r_bad["copyability_score"])

    def test_scan_deduplicates_trades_and_preserves_losers(self):
        win_t, _ = _winning_history(wallet="0xwin", n_conds=5, base_ts=T)
        lose_t = []
        for i in range(5):
            lose_t.append(_trade(f"lb{i}", f"0xl{i}", f"la{i}", "BUY", "0.70", "50", T - (5 - i) * 86400, wallet="0xlose"))
            lose_t.append(_trade(f"ls{i}", f"0xl{i}", f"la{i}", "SELL", "0.30", "50", T - (5 - i) * 86400 + 3600, wallet="0xlose"))

        def fake_history(wallet, limit):
            return (win_t, True) if wallet == "0xwin" else (lose_t, True)

        self.api.wallet_history.side_effect = fake_history
        self.api.final_payouts.return_value = {}
        cands = [
            {"wallet": "0xwin", "source": "leaderboard", "name": "Winner"},
            {"wallet": "0xlose", "source": "recent_trades", "name": "Loser"},
        ]

        s1 = scan(self.j, self.api, cands, trades_limit=100, min_trades=10, min_conditions=5, clock=lambda: T)
        s2 = scan(self.j, self.api, cands, trades_limit=100, min_trades=10, min_conditions=5, clock=lambda: T + 60)
        self.assertEqual(s1["wallets_observed"], 2)
        self.assertEqual(s1["counters"]["trades_inserted"], 20)
        # Re-scanning same trades must not duplicate rows
        self.assertEqual(s2["counters"].get("trades_inserted", 0), 0)

        rep = report(self.j, top=10)
        self.assertEqual(rep["observed_wallets"], 2)
        self.assertEqual(rep["stored_trades"], 20)
        self.assertEqual(rep["status_counts"], {"ranked": 2})
        # Both winner and loser retained (no survivorship bias drop)
        wallets = [x["wallet"] for x in rep["top_ranked"]]
        self.assertEqual(wallets, ["0xwin", "0xlose"])
        self.assertGreater(rep["top_ranked"][0]["composite_score"], rep["top_ranked"][1]["composite_score"])


if __name__ == "__main__":
    unittest.main()
