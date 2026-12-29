import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from risk_guard import RiskAuditLog, RiskLimits, evaluate_risk

NOW = 1_800_000_000
UTC_NOW = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
FRESH = datetime.fromtimestamp(NOW - 5, timezone.utc).isoformat()


def _state(**overrides):
    state = {
        "daily_realized_pnl": "0",
        "realized_pnl": "0",
        "peak_equity": "1000",
        "current_equity": "1000",
        "initial_equity": "1000",
        "open_positions": [],
        "market_exposure": {"m1": "0"},
        "portfolio_exposure": "0",
        "consecutive_losses": 0,
        "last_loss_timestamp": None,
        "latest_market_timestamp": FRESH,
        "latest_book_timestamp": FRESH,
    }
    state.update(overrides)
    return state


def _trade(**overrides):
    trade = {"market_id": "m1", "notional": "25"}
    trade.update(overrides)
    return trade


class RiskGuardTests(unittest.TestCase):
    def test_normal_allow_pass_through(self):
        result = evaluate_risk(_state(), _trade(), UTC_NOW)
        self.assertEqual(result["decision"], "ALLOW")
        self.assertEqual(result["triggered_rules"], [])
        self.assertEqual(result["mode"], "PAPER_RESEARCH_ONLY")

    def test_daily_realized_loss_limit_halts(self):
        limits = RiskLimits(max_daily_loss_abs="50", max_daily_loss_pct=None)
        result = evaluate_risk(_state(daily_realized_pnl="-51"), _trade(), UTC_NOW, limits)
        self.assertEqual(result["decision"], "HALT")
        self.assertIn("daily_loss_abs", result["triggered_rules"])

    def test_max_drawdown_absolute_and_percent_limits(self):
        limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs="100", max_drawdown_pct=None)
        result = evaluate_risk(_state(peak_equity="1000", current_equity="899"), _trade(), UTC_NOW, limits)
        self.assertEqual(result["decision"], "HALT")
        self.assertIn("drawdown_abs", result["triggered_rules"])

        pct_limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs=None, max_drawdown_pct="5")
        pct = evaluate_risk(_state(peak_equity="1000", current_equity="940"), _trade(), UTC_NOW, pct_limits)
        self.assertEqual(pct["decision"], "HALT")
        self.assertIn("drawdown_pct", pct["triggered_rules"])

    def test_exposure_and_position_caps_reject(self):
        pos_limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs=None, max_open_positions=1)
        pos = evaluate_risk(_state(open_positions=[{"market_id":"other"}]), _trade(), UTC_NOW, pos_limits)
        self.assertEqual(pos["decision"], "REJECT")
        self.assertIn("max_open_positions", pos["triggered_rules"])

        market_limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs=None,
                                   max_market_exposure="20", max_portfolio_exposure="500")
        market = evaluate_risk(_state(), _trade(notional="25"), UTC_NOW, market_limits)
        self.assertEqual(market["decision"], "REJECT")
        self.assertIn("max_market_exposure", market["triggered_rules"])

        portfolio_limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs=None,
                                       max_market_exposure="500", max_portfolio_exposure="20")
        portfolio = evaluate_risk(_state(), _trade(notional="25"), UTC_NOW, portfolio_limits)
        self.assertEqual(portfolio["decision"], "REJECT")
        self.assertIn("max_portfolio_exposure", portfolio["triggered_rules"])

    def test_consecutive_loss_cooldown_halts_then_expires(self):
        limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs=None,
                            max_consecutive_losses=3, cooldown_seconds=600)
        state = _state(consecutive_losses=3,
                       last_loss_timestamp=datetime.fromtimestamp(NOW - 100, timezone.utc).isoformat())
        active = evaluate_risk(state, _trade(), UTC_NOW, limits)
        self.assertEqual(active["decision"], "HALT")
        self.assertIn("consecutive_loss_cooldown", active["triggered_rules"])
        state["last_loss_timestamp"] = datetime.fromtimestamp(NOW - 700, timezone.utc).isoformat()
        expired = evaluate_risk(state, _trade(), UTC_NOW, limits)
        self.assertEqual(expired["decision"], "ALLOW")

    def test_stale_clock_skew_and_bad_utc_halt(self):
        limits = RiskLimits(max_daily_loss_abs=None, max_drawdown_abs=None, max_data_age_seconds=30)
        stale = evaluate_risk(_state(latest_book_timestamp=datetime.fromtimestamp(NOW - 40, timezone.utc).isoformat()),
                              _trade(), UTC_NOW, limits)
        self.assertEqual(stale["decision"], "HALT")
        self.assertIn("stale_or_skewed_data", stale["triggered_rules"])
        skew = evaluate_risk(_state(latest_market_timestamp=datetime.fromtimestamp(NOW + 20, timezone.utc).isoformat()),
                             _trade(), UTC_NOW, limits)
        self.assertEqual(skew["decision"], "HALT")
        self.assertIn("clock skew", skew["reason"])
        invalid = evaluate_risk(_state(latest_market_timestamp="not-a-time"), _trade(), UTC_NOW, limits)
        self.assertEqual(invalid["decision"], "HALT")

    def test_kill_switch_flag_and_file_override(self):
        direct = evaluate_risk(_state(), _trade(), UTC_NOW, kill_switch=True)
        self.assertEqual(direct["decision"], "HALT")
        self.assertIn("kill_switch", direct["triggered_rules"])
        with tempfile.TemporaryDirectory() as directory:
            flag = Path(directory) / "HALT"
            flag.write_text("stop")
            file_result = evaluate_risk(_state(), _trade(), UTC_NOW, kill_switch_file=flag)
            self.assertEqual(file_result["decision"], "HALT")
            self.assertIn("kill_switch_file", file_result["triggered_rules"])

    def test_fail_closed_missing_inputs_and_invalid_utc(self):
        missing = evaluate_risk({}, _trade(), UTC_NOW)
        self.assertEqual(missing["decision"], "HALT")
        invalid = evaluate_risk(_state(), _trade(), "2027-01-15T10:00:00")
        self.assertEqual(invalid["decision"], "HALT")

    def test_audit_log_records_decisions_without_raw_payload_or_secrets(self):
        result = evaluate_risk(_state(), _trade(), UTC_NOW)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "risk.sqlite3"
            with RiskAuditLog(path) as audit:
                row_id = audit.record(result, _state(), _trade(api_key="DO_NOT_STORE"))
                row = audit.db.execute("SELECT timestamp,decision,market_id,triggered_rules,thresholds,input_digest FROM risk_decisions WHERE id=?", (row_id,)).fetchone()
                self.assertEqual(row[1], "ALLOW")
                self.assertEqual(row[2], "m1")
                self.assertNotIn("DO_NOT_STORE", str(tuple(row)))
                self.assertEqual(audit.integrity_check(), ["ok"])
                self.assertEqual(audit.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")


if __name__ == "__main__":
    unittest.main()
