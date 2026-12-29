"""Paper/research-only deterministic risk circuit breaker; never submits orders."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

D = Decimal
MODEL_VERSION = "risk-guard-v1-paper"


def _utc_epoch(value):
    """Parse only explicit UTC ISO-8601 timestamps; numeric timestamps are rejected."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None or dt.utcoffset() is None or dt.utcoffset().total_seconds() != 0:
        return None
    try:
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def _money(value, field):
    try:
        n = D(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"missing or invalid {field}")
    if not n.is_finite():
        raise ValueError(f"missing or invalid {field}")
    return n


@dataclass(frozen=True)
class RiskLimits:
    max_daily_loss_abs: str | None = "100"
    max_daily_loss_pct: str | None = None
    max_drawdown_abs: str | None = "250"
    max_drawdown_pct: str | None = None
    max_open_positions: int = 10
    max_market_exposure: str = "100"
    max_portfolio_exposure: str = "500"
    max_consecutive_losses: int = 5
    cooldown_seconds: int = 3600
    max_data_age_seconds: int = 60
    max_clock_skew_seconds: int = 5

    def validate(self):
        for key in ("max_daily_loss_abs", "max_daily_loss_pct", "max_drawdown_abs", "max_drawdown_pct",
                    "max_market_exposure", "max_portfolio_exposure"):
            value = getattr(self, key)
            if value is not None and _money(value, key) < 0:
                raise ValueError(f"{key} must be nonnegative")
        if self.max_daily_loss_pct is not None and _money(self.max_daily_loss_pct, "max_daily_loss_pct") > 100:
            raise ValueError("max_daily_loss_pct must be <= 100")
        if self.max_drawdown_pct is not None and _money(self.max_drawdown_pct, "max_drawdown_pct") > 100:
            raise ValueError("max_drawdown_pct must be <= 100")
        if self.max_open_positions < 0 or self.max_consecutive_losses < 0:
            raise ValueError("position/loss count limits must be nonnegative")
        if min(self.cooldown_seconds, self.max_data_age_seconds, self.max_clock_skew_seconds) < 0:
            raise ValueError("time limits must be nonnegative")


def _result(action, reason, triggered, thresholds, timestamp, market_id=None):
    return {"decision": action, "reason": reason, "triggered_rules": triggered,
            "thresholds": thresholds, "timestamp": timestamp, "market_id": market_id,
            "model_version": MODEL_VERSION, "mode": "PAPER_RESEARCH_ONLY"}


def evaluate_risk(portfolio_state, proposed_trade, timestamp, limits=None, *,
                  kill_switch=False, kill_switch_file=None):
    """Pure deterministic risk decision. HALT is global/data risk; REJECT is trade-specific.

    Required state keys: daily_realized_pnl, realized_pnl, peak_equity, current_equity,
    initial_equity, open_positions, market_exposure, portfolio_exposure,
    consecutive_losses, latest_market_timestamp, latest_book_timestamp.
    Required proposal keys: market_id and notional.
    """
    limits = limits or RiskLimits()
    try:
        limits.validate()
    except (ValueError, TypeError) as exc:
        return _result("HALT", f"invalid risk configuration: {exc}", ["invalid_limits"], {}, timestamp)
    now = _utc_epoch(timestamp)
    market_id = proposed_trade.get("market_id") if isinstance(proposed_trade, dict) else None
    thresholds = asdict(limits)
    if now is None:
        return _result("HALT", "evaluation timestamp must be explicit UTC", ["invalid_evaluation_timestamp"], thresholds, timestamp, market_id)
    if not isinstance(portfolio_state, dict) or not isinstance(proposed_trade, dict):
        return _result("HALT", "portfolio state or proposal missing", ["invalid_input"], thresholds, timestamp, market_id)

    if kill_switch:
        return _result("HALT", "kill switch enabled", ["kill_switch"], thresholds, timestamp, market_id)
    if kill_switch_file:
        try:
            if Path(kill_switch_file).is_file():
                return _result("HALT", "kill-switch file exists", ["kill_switch_file"], thresholds, timestamp, market_id)
        except OSError:
            return _result("HALT", "kill-switch file cannot be checked", ["kill_switch_unavailable"], thresholds, timestamp, market_id)

    required = ("daily_realized_pnl", "realized_pnl", "peak_equity", "current_equity", "initial_equity",
                "open_positions", "market_exposure", "portfolio_exposure", "consecutive_losses",
                "latest_market_timestamp", "latest_book_timestamp")
    missing = [key for key in required if key not in portfolio_state]
    if missing:
        return _result("HALT", "portfolio state incomplete: " + ", ".join(missing), ["incomplete_state"], thresholds, timestamp, market_id)

    stale = []
    for key in ("latest_market_timestamp", "latest_book_timestamp"):
        ts = _utc_epoch(portfolio_state.get(key))
        if ts is None:
            stale.append(f"{key} missing or invalid UTC")
        elif ts - now > limits.max_clock_skew_seconds:
            stale.append(f"{key} clock skew exceeds limit")
        elif now - ts > limits.max_data_age_seconds:
            stale.append(f"{key} is stale")
    if stale:
        return _result("HALT", "; ".join(stale), ["stale_or_skewed_data"], thresholds, timestamp, market_id)

    try:
        daily_pnl = _money(portfolio_state["daily_realized_pnl"], "daily_realized_pnl")
        realized = _money(portfolio_state["realized_pnl"], "realized_pnl")
        peak = _money(portfolio_state["peak_equity"], "peak_equity")
        equity = _money(portfolio_state["current_equity"], "current_equity")
        initial = _money(portfolio_state["initial_equity"], "initial_equity")
        current_open = len(portfolio_state["open_positions"])
        market_exposure_map = portfolio_state["market_exposure"]
        portfolio_exposure = _money(portfolio_state["portfolio_exposure"], "portfolio_exposure")
        consecutive = int(portfolio_state["consecutive_losses"])
        proposed = _money(proposed_trade.get("notional"), "proposed notional")
        if proposed <= 0 or initial <= 0 or not isinstance(market_exposure_map, dict):
            raise ValueError("invalid exposure, proposal, or initial equity")
        daily_abs = _money(limits.max_daily_loss_abs, "max_daily_loss_abs") if limits.max_daily_loss_abs is not None else None
        daily_pct = _money(limits.max_daily_loss_pct, "max_daily_loss_pct") if limits.max_daily_loss_pct is not None else None
        drawdown_abs = _money(limits.max_drawdown_abs, "max_drawdown_abs") if limits.max_drawdown_abs is not None else None
        drawdown_pct = _money(limits.max_drawdown_pct, "max_drawdown_pct") if limits.max_drawdown_pct is not None else None
        market_limit = _money(limits.max_market_exposure, "max_market_exposure")
        portfolio_limit = _money(limits.max_portfolio_exposure, "max_portfolio_exposure")
        market_exposure = _money(market_exposure_map.get(market_id, 0), "market exposure")
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        return _result("HALT", f"invalid portfolio/proposal data: {exc}", ["invalid_state_values"], thresholds, timestamp, market_id)

    triggered = []
    reasons = []
    daily_loss = max(D(0), -daily_pnl)
    if daily_abs is not None and daily_loss >= daily_abs:
        triggered.append("daily_loss_abs")
        reasons.append(f"daily realized loss {daily_loss} >= {daily_abs}")
    if daily_pct is not None and daily_loss / initial * 100 >= daily_pct:
        triggered.append("daily_loss_pct")
        reasons.append(f"daily realized loss percent {(daily_loss / initial * 100):.4f} >= {daily_pct}")
    drawdown = max(D(0), peak - equity)
    if drawdown_abs is not None and drawdown >= drawdown_abs:
        triggered.append("drawdown_abs")
        reasons.append(f"drawdown {drawdown} >= {drawdown_abs}")
    if drawdown_pct is not None and peak > 0 and drawdown / peak * 100 >= drawdown_pct:
        triggered.append("drawdown_pct")
        reasons.append(f"drawdown percent {(drawdown / peak * 100):.4f} >= {drawdown_pct}")
    if triggered:
        return _result("HALT", "; ".join(reasons), triggered, thresholds, timestamp, market_id)

    if consecutive >= limits.max_consecutive_losses and limits.max_consecutive_losses > 0:
        last_loss = _utc_epoch(portfolio_state.get("last_loss_timestamp"))
        if last_loss is None:
            return _result("HALT", "consecutive-loss cooldown active but last-loss timestamp is missing/invalid UTC",
                           ["consecutive_loss_cooldown_missing_timestamp"], thresholds, timestamp, market_id)
        elapsed = now - last_loss
        if elapsed < 0 or elapsed <= limits.cooldown_seconds:
            return _result("HALT", "consecutive-loss cooldown active", ["consecutive_loss_cooldown"],
                           {**thresholds, "cooldown_elapsed_seconds": elapsed}, timestamp, market_id)

    if not market_id:
        return _result("REJECT", "proposal market_id is required", ["missing_market_id"], thresholds, timestamp, market_id)
    if current_open >= limits.max_open_positions:
        return _result("REJECT", f"open positions {current_open} >= {limits.max_open_positions}",
                       ["max_open_positions"], thresholds, timestamp, market_id)
    if market_exposure + proposed > market_limit:
        return _result("REJECT", f"market exposure {market_exposure + proposed} > {market_limit}",
                       ["max_market_exposure"], thresholds, timestamp, market_id)
    if portfolio_exposure + proposed > portfolio_limit:
        return _result("REJECT", f"portfolio exposure {portfolio_exposure + proposed} > {portfolio_limit}",
                       ["max_portfolio_exposure"], thresholds, timestamp, market_id)
    return _result("ALLOW", "all configured risk checks passed", [], thresholds, timestamp, market_id)


SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_decisions (
 id INTEGER PRIMARY KEY,
 timestamp TEXT NOT NULL,
 decision TEXT NOT NULL CHECK(decision IN ('ALLOW','REJECT','HALT')),
 market_id TEXT,
 reason TEXT NOT NULL,
 triggered_rules TEXT NOT NULL,
 thresholds TEXT NOT NULL,
 input_digest TEXT NOT NULL,
 model_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS risk_decisions_time ON risk_decisions(timestamp);
"""


class RiskAuditLog:
    """WAL-backed audit store; persists sanitized risk fields only."""
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def record(self, decision, state=None, proposal=None):
        # Do not store arbitrary state/proposal payloads, which may contain secrets.
        fields = {"market_id": (proposal or {}).get("market_id"),
                  "notional": (proposal or {}).get("notional"),
                  "decision": decision.get("decision")}
        digest = __import__("hashlib").sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self.db.execute("""INSERT INTO risk_decisions
                (timestamp,decision,market_id,reason,triggered_rules,thresholds,input_digest,model_version)
                VALUES(?,?,?,?,?,?,?,?)""",
                (decision["timestamp"], decision["decision"], decision.get("market_id"), decision["reason"],
                 json.dumps(decision["triggered_rules"], sort_keys=True),
                 json.dumps(decision["thresholds"], sort_keys=True), digest, MODEL_VERSION))
            self.db.execute("COMMIT")
            return cur.lastrowid
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def integrity_check(self):
        return [row[0] for row in self.db.execute("PRAGMA integrity_check")]
