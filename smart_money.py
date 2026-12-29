"""Public-data-only Smart Money wallet scoring diagnostics, not a trading account."""
import argparse
import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path

from research import (PublicData, canonical, decimal, epoch, fee_amount,
                      fingerprint, validate_book)

DEFAULT_FEE_BPS = D("100")  # Explicit assumed flat taker fee when market schedule is absent.
DEFAULT_COPY_NOTIONAL = D("25")
DEFAULT_MIN_TRADES = 10
DEFAULT_MIN_CONDITIONS = 3
PRIOR_CONDITIONS = 10.0
HALF_LIFE_DAYS = 30.0
ADVERSE_PTS_PER_MIN = 0.002  # Matches main.py lane_stats stress-test assumption.
MAX_COPY_SLIPPAGE = D("0.02")
STALE_WALLET_DAYS = 90.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS wallet_scans (
 id INTEGER PRIMARY KEY, started REAL NOT NULL, completed REAL NOT NULL, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wallet_observations (
 id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, at REAL NOT NULL,
 source_key TEXT UNIQUE NOT NULL, source TEXT NOT NULL, name TEXT, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS wallet_obs_wallet_time ON wallet_observations(wallet, at);
CREATE TABLE IF NOT EXISTS wallet_trades (
 trade_key TEXT PRIMARY KEY, wallet TEXT NOT NULL, condition_id TEXT NOT NULL,
 asset_id TEXT NOT NULL, outcome TEXT, side TEXT NOT NULL,
 price TEXT NOT NULL, size TEXT NOT NULL, timestamp REAL NOT NULL,
 source_key TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS wallet_trades_wallet_time ON wallet_trades(wallet, timestamp);
CREATE TABLE IF NOT EXISTS wallet_payouts (
 asset_id TEXT NOT NULL, condition_id TEXT NOT NULL, outcome TEXT NOT NULL,
 payout TEXT NOT NULL, verified_at REAL NOT NULL, source TEXT NOT NULL, data TEXT NOT NULL,
 PRIMARY KEY(asset_id, condition_id, outcome)
);
CREATE TABLE IF NOT EXISTS wallet_scores (
 id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, scored_at REAL NOT NULL,
 scan_id INTEGER REFERENCES wallet_scans(id), status TEXT NOT NULL,
 composite_score REAL, realized_net_roi TEXT, unsettled_notional TEXT NOT NULL,
 data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS wallet_scores_wallet_time ON wallet_scores(wallet, scored_at);
CREATE INDEX IF NOT EXISTS wallet_scores_status ON wallet_scores(status, composite_score);
"""


def _trade_key(t):
    return str(t.get("id") or fingerprint({
        k: t.get(k) for k in (
            "transaction_hash", "log_index", "proxy_wallet", "token_id",
            "condition_id", "timestamp", "side", "price", "size",
        )
    }))


def _utc_day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, float(x)))


def _wilson_lower(wins, n, z=1.96):
    """Conservative Wilson score interval lower bound for win rate."""
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1.0 + (z * z) / n
    center = p + (z * z) / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)
    return _clamp((center - margin) / denom)


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def scan(self, start, end, summary):
        with self.db:
            c = self.db.execute(
                "INSERT INTO wallet_scans(started,completed,summary) VALUES(?,?,?)",
                (start, end, canonical(summary)),
            )
        return c.lastrowid

    def observe_wallet(self, wallet, at, source, source_key, name=None, data=None):
        with self.db:
            c = self.db.execute(
                "INSERT OR IGNORE INTO wallet_observations(wallet,at,source_key,source,name,data) "
                "VALUES(?,?,?,?,?,?)",
                (wallet, at, source_key, source, name, canonical(data or {})),
            )
        return c.lastrowid if c.rowcount else None

    def record_trades(self, wallet, trades, source_key):
        inserted = 0
        with self.db:
            for t in trades:
                ts = epoch(t.get("timestamp"))
                side = str(t.get("side") or "").upper()
                condition = t.get("condition_id")
                asset = t.get("token_id")
                if not ts or side not in ("BUY", "SELL") or not condition or not asset:
                    continue
                try:
                    price = decimal(t.get("price"))
                    size = decimal(t.get("size"))
                    if not (0 < price < 1) or size <= 0:
                        continue
                except ValueError:
                    continue
                key = _trade_key(t)
                c = self.db.execute(
                    "INSERT OR IGNORE INTO wallet_trades("
                    "trade_key,wallet,condition_id,asset_id,outcome,side,price,size,timestamp,source_key,data"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key, wallet, str(condition), str(asset),
                        t.get("outcome"), side, str(price), str(size),
                        ts, source_key, canonical(t),
                    ),
                )
                inserted += c.rowcount
        return inserted

    def record_payout(self, asset_id, condition_id, outcome, payout, verified_at, source, data=None):
        val = decimal(payout)
        if not (0 <= val <= 1):
            raise ValueError("invalid payout value")
        with self.db:
            self.db.execute(
                "INSERT INTO wallet_payouts(asset_id,condition_id,outcome,payout,verified_at,source,data) "
                "VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(asset_id,condition_id,outcome) DO UPDATE SET "
                "payout=excluded.payout,verified_at=excluded.verified_at,source=excluded.source,data=excluded.data",
                (str(asset_id), str(condition_id), str(outcome), str(val), verified_at, source, canonical(data or {})),
            )

    def get_wallet_trades(self, wallet):
        rows = self.db.execute(
            "SELECT * FROM wallet_trades WHERE wallet=? ORDER BY timestamp ASC, trade_key ASC",
            (wallet,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_payouts(self):
        rows = self.db.execute("SELECT * FROM wallet_payouts").fetchall()
        out = {}
        for r in rows:
            out[(r["asset_id"], r["condition_id"].lower(), r["outcome"])] = decimal(r["payout"])
        return out

    def save_score(self, wallet, scored_at, scan_id, result):
        with self.db:
            c = self.db.execute(
                "INSERT INTO wallet_scores("
                "wallet,scored_at,scan_id,status,composite_score,realized_net_roi,unsettled_notional,data"
                ") VALUES(?,?,?,?,?,?,?,?)",
                (
                    wallet, scored_at, scan_id, result["status"],
                    result["composite_score"], result["realized_net_roi"],
                    result["unsettled_notional"], canonical(result),
                ),
            )
        return c.lastrowid


def flat_fee_model(fee_bps=DEFAULT_FEE_BPS):
    bps = decimal(fee_bps)
    if not (0 <= bps <= 10000):
        raise ValueError("fee bps must be between 0 and 10000")
    return {"kind": "flat", "rate": str(bps / D("10000"))}


def estimate_book_copyability(book, asset_id, condition_id, now, copy_notional=DEFAULT_COPY_NOTIONAL,
                              max_age=30, max_slippage=MAX_COPY_SLIPPAGE):
    """Estimate copyable fill slippage for a hypothetical taker buy on a live book."""
    try:
        bids, asks = validate_book(book, asset_id, condition_id, now, max_age=max_age)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        return {"fillable": False, "reason": str(exc), "slippage": None, "spread": None}
    best_bid, best_ask = bids[0][0], asks[0][0]
    spread = best_ask - best_bid
    budget = decimal(copy_notional)
    remain = budget
    shares = D(0)
    notional = D(0)
    for price, avail in asks:
        take_shares = min(avail, remain / price).quantize(D("0.01"), rounding=ROUND_DOWN)
        if take_shares <= 0:
            continue
        cost = take_shares * price
        shares += take_shares
        notional += cost
        remain -= cost
        if remain <= D("0.01"):
            break
    if shares <= 0 or remain > D("0.05") * budget:
        return {"fillable": False, "reason": "insufficient displayed ask depth",
                "slippage": None, "spread": str(spread)}
    avg_price = notional / shares
    slippage = (avg_price - best_ask) / best_ask
    return {
        "fillable": slippage <= max_slippage,
        "reason": None if slippage <= max_slippage else "slippage exceeds cap",
        "avg_price": str(avg_price),
        "best_ask": str(best_ask),
        "spread": str(spread),
        "slippage": str(slippage),
        "filled_notional": str(notional),
    }


def _reconcile_positions(trades, payouts, fee_models=None, default_fee_model=None):
    """FIFO cost-basis accounting separating realized vs unsettled exposure."""
    if default_fee_model is None:
        default_fee_model = flat_fee_model(DEFAULT_FEE_BPS)
    fee_models = fee_models or {}
    # Sort chronologically; deduplicate by trade_key.
    seen = set()
    clean = []
    for t in sorted(trades, key=lambda x: (epoch(x.get("timestamp")) or 0, _trade_key(x))):
        key = t.get("trade_key") or _trade_key(t)
        if key in seen:
            continue
        seen.add(key)
        ts = epoch(t.get("timestamp"))
        side = str(t.get("side") or "").upper()
        cond = str(t.get("condition_id") or "")
        asset = str(t.get("asset_id") or t.get("token_id") or "")
        outcome = str(t.get("outcome") or "")
        if not ts or side not in ("BUY", "SELL") or not cond or not asset:
            continue
        try:
            price = decimal(t.get("price"))
            size = decimal(t.get("size"))
            if not (0 < price < 1) or size <= 0:
                continue
        except ValueError:
            continue
        clean.append({
            "key": key, "ts": ts, "side": side, "condition_id": cond,
            "asset_id": asset, "outcome": outcome, "price": price, "size": size,
        })

    lots = defaultdict(list)  # (asset_id, cond_lower, outcome) -> [[qty, unit_cost_incl_fee], ...]
    realized_events = []
    unmatched_sell_shares = D(0)
    extreme_price_trades = 0
    buy_notional_total = D(0)
    fee_source_counts = Counter()

    for tr in clean:
        cond_l = tr["condition_id"].lower()
        k = (tr["asset_id"], cond_l, tr["outcome"])
        if tr["price"] < D("0.05") or tr["price"] > D("0.95"):
            extreme_price_trades += 1
        model = fee_models.get(cond_l)
        if model is None:
            model = default_fee_model
            fee_source_counts["assumed_flat"] += 1
        else:
            fee_source_counts["market_schedule"] += 1
        fee = fee_amount(tr["price"], tr["size"], model)
        if tr["side"] == "BUY":
            gross = tr["price"] * tr["size"]
            total_cost = gross + fee
            buy_notional_total += gross
            lots[k].append([tr["size"], total_cost / tr["size"]])
        else:
            # SELL against FIFO lots
            qty_to_close = tr["size"]
            proceeds_per_share = (tr["price"] * tr["size"] - fee) / tr["size"]
            closed_qty = D(0)
            closed_cost = D(0)
            while qty_to_close > 0 and lots[k]:
                lot_qty, lot_unit_cost = lots[k][0]
                take = min(qty_to_close, lot_qty)
                closed_qty += take
                closed_cost += take * lot_unit_cost
                lot_qty -= take
                qty_to_close -= take
                if lot_qty == 0:
                    lots[k].pop(0)
                else:
                    lots[k][0][0] = lot_qty
            if qty_to_close > 0:
                unmatched_sell_shares += qty_to_close
            if closed_qty > 0:
                closed_proceeds = closed_qty * proceeds_per_share
                realized_events.append({
                    "condition_id": tr["condition_id"],
                    "asset_id": tr["asset_id"],
                    "outcome": tr["outcome"],
                    "close_type": "sell",
                    "close_at": tr["ts"],
                    "shares": closed_qty,
                    "cost_basis": closed_cost,
                    "proceeds": closed_proceeds,
                    "net_pnl": closed_proceeds - closed_cost,
                })

    # Settle remaining open lots against verified binary payouts (0 or 1 only).
    unsettled_positions = []
    unsettled_notional = D(0)
    fractional_excluded = 0
    for k, open_lots in lots.items():
        if not open_lots:
            continue
        asset_id, cond_l, outcome = k
        total_qty = sum((q for q, _ in open_lots), D(0))
        total_cost = sum((q * c for q, c in open_lots), D(0))
        payout = payouts.get((asset_id, cond_l, outcome))
        if payout is not None:
            if payout not in (D(0), D(1)):
                # Exclude fractional payouts from binary realized scoring.
                fractional_excluded += 1
                unsettled_notional += total_cost
                unsettled_positions.append({
                    "condition_id": cond_l, "asset_id": asset_id, "outcome": outcome,
                    "shares": str(total_qty), "cost_basis": str(total_cost),
                    "reason": "fractional_payout_excluded",
                })
                continue
            proceeds = total_qty * payout
            realized_events.append({
                "condition_id": cond_l,
                "asset_id": asset_id,
                "outcome": outcome,
                "close_type": "settlement",
                "close_at": None,  # Filled below if unavailable from trade.
                "shares": total_qty,
                "cost_basis": total_cost,
                "proceeds": proceeds,
                "net_pnl": proceeds - total_cost,
            })
        else:
            unsettled_notional += total_cost
            unsettled_positions.append({
                "condition_id": cond_l, "asset_id": asset_id, "outcome": outcome,
                "shares": str(total_qty), "cost_basis": str(total_cost),
                "reason": "unsettled",
            })

    return {
        "valid_trades": clean,
        "realized_events": realized_events,
        "unsettled_positions": unsettled_positions,
        "unsettled_notional": unsettled_notional,
        "unmatched_sell_shares": unmatched_sell_shares,
        "extreme_price_trades": extreme_price_trades,
        "fractional_excluded": fractional_excluded,
        "buy_notional_total": buy_notional_total,
        "fee_source_counts": dict(fee_source_counts),
    }


def score_wallet(wallet, trades, payouts, now=None, fee_models=None,
                 fee_bps=DEFAULT_FEE_BPS, min_trades=DEFAULT_MIN_TRADES,
                 min_conditions=DEFAULT_MIN_CONDITIONS,
                 copy_notional=DEFAULT_COPY_NOTIONAL, latency_seconds=5,
                 book_checks=None, discovery_source="unknown",
                 half_life_days=HALF_LIFE_DAYS, prior_conditions=PRIOR_CONDITIONS,
                 adverse_pts_per_min=ADVERSE_PTS_PER_MIN):
    """Score a single wallet on measurable, copyable, realized-only criteria."""
    now = time.time() if now is None else now
    default_model = flat_fee_model(fee_bps)
    acct = _reconcile_positions(trades, payouts, fee_models=fee_models, default_fee_model=default_model)
    clean = acct["valid_trades"]
    realized = acct["realized_events"]

    # Backfill settlement close_at with latest trade timestamp in that condition if absent.
    last_cond_ts = {}
    for tr in clean:
        cl = tr["condition_id"].lower()
        last_cond_ts[cl] = max(last_cond_ts.get(cl, 0), tr["ts"])
    for ev in realized:
        if ev["close_at"] is None:
            ev["close_at"] = last_cond_ts.get(ev["condition_id"].lower(), now)

    # Aggregate realized metrics by distinct condition_id.
    cond_stats = defaultdict(lambda: {"cost": D(0), "pnl": D(0), "close_at": 0.0, "events": 0})
    for ev in realized:
        cl = ev["condition_id"].lower()
        cs = cond_stats[cl]
        cs["cost"] += ev["cost_basis"]
        cs["pnl"] += ev["net_pnl"]
        cs["events"] += 1
        cs["close_at"] = max(cs["close_at"], ev["close_at"])

    n_trades = len(clean)
    n_conditions = len(cond_stats)
    unique_traded_conditions = len({tr["condition_id"].lower() for tr in clean})
    realized_cost = sum((cs["cost"] for cs in cond_stats.values()), D(0))
    realized_pnl = sum((cs["pnl"] for cs in cond_stats.values()), D(0))
    unsettled_notional = acct["unsettled_notional"]

    # Determine latest activity timestamp for staleness check.
    last_trade_at = max((tr["ts"] for tr in clean), default=None)
    days_since_last_trade = (now - last_trade_at) / 86400.0 if last_trade_at is not None else None
    stale_wallet = days_since_last_trade is not None and days_since_last_trade > STALE_WALLET_DAYS

    base = {
        "mode": "PAPER_SMART_MONEY_DIAGNOSTIC",
        "wallet": wallet,
        "scored_at": now,
        "discovery_source": discovery_source,
        "valid_trade_count": n_trades,
        "unique_traded_conditions": unique_traded_conditions,
        "realized_condition_count": n_conditions,
        "realized_cost_basis": str(realized_cost),
        "realized_net_pnl": str(realized_pnl),
        "unsettled_notional": str(unsettled_notional),
        "unsettled_position_count": len(acct["unsettled_positions"]),
        "fractional_excluded_count": acct["fractional_excluded"],
        "unmatched_sell_shares": str(acct["unmatched_sell_shares"]),
        "fee_model_assumption": f"{fee_bps} bps flat taker fee fallback" if acct["fee_source_counts"].get("assumed_flat") else "market fee schedules",
        "fee_source_counts": acct["fee_source_counts"],
        "latency_seconds": latency_seconds,
        "adverse_pts_per_min_assumption": adverse_pts_per_min,
        "copy_notional": str(copy_notional),
        "last_trade_at": last_trade_at,
        "days_since_last_trade": round(days_since_last_trade, 2) if days_since_last_trade is not None else None,
        "stale_wallet": stale_wallet,
    }

    if n_trades < min_trades or n_conditions < min_conditions or realized_cost <= 0:
        status = "unverified" if n_trades >= min_trades and n_conditions == 0 else "insufficient_sample"
        base.update({
            "status": status,
            "composite_score": None,
            "realized_net_roi": None,
            "shrunk_net_roi": None,
            "confidence": round(n_conditions / (n_conditions + prior_conditions), 4) if n_conditions else 0.0,
            "reason": f"requires >={min_trades} trades and >={min_conditions} realized conditions",
        })
        return base

    realized_roi = float(realized_pnl / realized_cost)
    confidence = n_conditions / (n_conditions + prior_conditions)
    shrunk_roi = confidence * realized_roi

    # Condition-level wins, profit factor, and HHI concentration.
    wins = sum(1 for cs in cond_stats.values() if cs["pnl"] > 0)
    gross_wins = sum((cs["pnl"] for cs in cond_stats.values() if cs["pnl"] > 0), D(0))
    gross_losses = sum((-cs["pnl"] for cs in cond_stats.values() if cs["pnl"] < 0), D(0))
    profit_factor = float(gross_wins / gross_losses) if gross_losses > 0 else (None if gross_wins == 0 else float("inf"))
    win_rate = wins / n_conditions
    win_rate_wilson_lb = _wilson_lower(wins, n_conditions)
    hhi = sum((float(cs["cost"] / realized_cost) ** 2) for cs in cond_stats.values())
    # Normalized HHI: 0 = perfectly diversified, 1 = single condition.
    hhi_norm = (hhi - 1.0 / n_conditions) / (1.0 - 1.0 / n_conditions) if n_conditions > 1 else 1.0
    hhi_norm = _clamp(hhi_norm)

    # Time consistency across UTC days.
    day_pnl = defaultdict(lambda: D(0))
    for ev in realized:
        day_pnl[_utc_day(ev["close_at"])] += ev["net_pnl"]
    active_utc_days = len(day_pnl)
    positive_day_rate = sum(1 for v in day_pnl.values() if v > 0) / active_utc_days if active_utc_days else 0.0

    # Recency-weighted ROI across resolved conditions.
    rw_num = 0.0
    rw_den = 0.0
    for cs in cond_stats.values():
        age_days = max(0.0, (now - cs["close_at"]) / 86400.0)
        weight = 0.5 ** (age_days / half_life_days)
        c_cost = float(cs["cost"])
        rw_num += weight * float(cs["pnl"])
        rw_den += weight * c_cost
    recency_weighted_roi = (rw_num / rw_den) if rw_den > 0 else 0.0

    # Realized equity curve & max drawdown.
    ordered_events = sorted(realized, key=lambda e: (e["close_at"], e["condition_id"], e["asset_id"]))
    equity = D(0)
    peak = D(0)
    max_dd = D(0)
    for ev in ordered_events:
        equity += ev["net_pnl"]
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    dd_denom = max(peak, realized_cost)
    max_dd_pct = float(max_dd / dd_denom) if dd_denom > 0 else 0.0
    open_risk_ratio = float(unsettled_notional / (realized_cost + unsettled_notional)) if (realized_cost + unsettled_notional) > 0 else 0.0

    # Copyability score: latency adverse drift + extreme-price ratio + live book check penalties.
    extreme_ratio = acct["extreme_price_trades"] / n_trades if n_trades else 0.0
    latency_drift = (latency_seconds / 60.0) * adverse_pts_per_min
    latency_penalty = _clamp(latency_drift / 0.05)  # 5¢ adverse drift => full latency penalty
    extreme_penalty = _clamp(extreme_ratio / 0.50)

    slippage_penalty = 0.0
    fillable_rate = None
    avg_slippage = None
    if book_checks:
        fillable_count = sum(1 for bc in book_checks if bc.get("fillable"))
        fillable_rate = fillable_count / len(book_checks)
        slips = [float(decimal(bc["slippage"])) for bc in book_checks if bc.get("slippage") is not None]
        avg_slippage = sum(slips) / len(slips) if slips else None
        slip_term = _clamp((avg_slippage or 0.0) / float(MAX_COPY_SLIPPAGE)) if slips else 1.0
        slippage_penalty = _clamp((1.0 - fillable_rate) * 0.7 + slip_term * 0.3)

    if book_checks:
        copyability_penalty = _clamp(0.45 * slippage_penalty + 0.30 * extreme_penalty + 0.25 * latency_penalty)
    else:
        copyability_penalty = _clamp(0.60 * extreme_penalty + 0.40 * latency_penalty)
    copyability_score = _clamp(1.0 - copyability_penalty)

    # Composite 0..100 score (transparent additive weights).
    def _roi_unit(r):
        return _clamp((r + 0.10) / 0.30)

    edge_pts = 35.0 * _roi_unit(shrunk_roi)
    consistency_pts = 20.0 * (0.5 * (1.0 - hhi_norm) + 0.5 * win_rate_wilson_lb)
    recency_pts = 15.0 * _roi_unit(recency_weighted_roi)
    risk_pts = 15.0 * (1.0 - _clamp(max_dd_pct / 0.50))
    copy_pts = 15.0 * copyability_score
    composite = round(edge_pts + consistency_pts + recency_pts + risk_pts + copy_pts, 2)

    base.update({
        "status": "ranked",
        "composite_score": composite,
        "realized_net_roi": str(Decimal_round(realized_roi)),
        "shrunk_net_roi": str(Decimal_round(shrunk_roi)),
        "recency_weighted_roi": str(Decimal_round(recency_weighted_roi)),
        "confidence": round(confidence, 4),
        "condition_win_rate": round(win_rate, 4),
        "condition_win_rate_wilson_lb": round(win_rate_wilson_lb, 4),
        "profit_factor": round(profit_factor, 4) if profit_factor is not None and math.isfinite(profit_factor) else None,
        "hhi": round(hhi, 4),
        "hhi_normalized": round(hhi_norm, 4),
        "active_utc_days": active_utc_days,
        "positive_utc_day_rate": round(positive_day_rate, 4),
        "max_drawdown_usd": str(max_dd.quantize(D("0.01"))),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "open_risk_ratio": round(open_risk_ratio, 4),
        "extreme_price_ratio": round(extreme_ratio, 4),
        "copyability_score": round(copyability_score, 4),
        "copyability_penalty": round(copyability_penalty, 4),
        "live_book_checks": len(book_checks or []),
        "live_fillable_rate": round(fillable_rate, 4) if fillable_rate is not None else None,
        "live_avg_slippage": round(avg_slippage, 6) if avg_slippage is not None else None,
        "components": {
            "edge_35": round(edge_pts, 2),
            "consistency_20": round(consistency_pts, 2),
            "recency_15": round(recency_pts, 2),
            "risk_15": round(risk_pts, 2),
            "copyability_15": round(copy_pts, 2),
        },
    })
    return base


def Decimal_round(val):
    return D(str(round(float(val), 6)))


def scan(j, api, candidates, trades_limit=500, min_trades=DEFAULT_MIN_TRADES,
         min_conditions=DEFAULT_MIN_CONDITIONS, copy_notional=DEFAULT_COPY_NOTIONAL,
         latency_seconds=5, fee_bps=DEFAULT_FEE_BPS, clock=time.time):
    """Ingest candidate wallets, verify settled payouts, score all observed wallets."""
    start = clock()
    counts = Counter()
    seen_wallets = set()
    scan_id = j.scan(start, start, {"status": "running"})

    payouts = j.get_payouts()
    tokens_to_check = {}
    wallet_meta = {}

    for cand in candidates:
        wallet = str(cand.get("wallet") or cand.get("proxyWallet") or "").strip().lower()
        if not wallet or wallet in seen_wallets:
            continue
        seen_wallets.add(wallet)
        source = cand.get("source") or "unknown"
        name = cand.get("name") or cand.get("pseudonym")
        obs_key = fingerprint({"wallet": wallet, "source": source, "bucket": int(start // 60)})
        j.observe_wallet(wallet, start, source, obs_key, name=name, data=cand)
        wallet_meta[wallet] = {"source": source, "name": name}
        try:
            history, complete = api.wallet_history(wallet, trades_limit)
            inserted = j.record_trades(wallet, history, source_key=obs_key)
            counts["trades_inserted"] += inserted
            if not complete:
                counts["truncated_histories"] += 1
            for t in history:
                asset = t.get("token_id")
                cond = t.get("condition_id")
                outcome = t.get("outcome")
                if asset and cond and outcome:
                    k = (str(asset), str(cond).lower(), str(outcome))
                    if k not in payouts:
                        tokens_to_check[k] = (str(asset), str(cond), str(outcome))
        except Exception as exc:
            counts[f"history_error:{type(exc).__name__}"] += 1

    # Batch-verify payouts for unknown tokens (max 50 per call matching PublicData limit).
    token_list = list(tokens_to_check.values())
    for i in range(0, len(token_list), 50):
        batch = token_list[i:i + 50]
        try:
            resolved = api.final_payouts(batch)
            for asset, cond, outcome in batch:
                info = resolved.get(str(asset))
                if info and info.get("payout") is not None:
                    j.record_payout(asset, cond, outcome, info["payout"], clock(), info.get("source", "Data API v2"), info.get("raw"))
                    payouts[(str(asset), str(cond).lower(), str(outcome))] = decimal(info["payout"])
                    counts["payouts_verified"] += 1
        except Exception as exc:
            counts[f"payout_error:{type(exc).__name__}"] += 1

    # Score every observed wallet (including losers / insufficient samples) to avoid survivorship bias.
    scored_statuses = Counter()
    now = clock()
    for wallet, meta in wallet_meta.items():
        w_trades = j.get_wallet_trades(wallet)
        result = score_wallet(
            wallet, w_trades, payouts, now=now, fee_bps=fee_bps,
            min_trades=min_trades, min_conditions=min_conditions,
            copy_notional=copy_notional, latency_seconds=latency_seconds,
            discovery_source=meta["source"],
        )
        j.save_score(wallet, now, scan_id, result)
        scored_statuses[result["status"]] += 1

    summary = {
        "mode": "PAPER_SMART_MONEY_DIAGNOSTIC",
        "wallets_observed": len(wallet_meta),
        "status_counts": dict(scored_statuses),
        "counters": dict(counts),
    }
    with j.db:
        j.db.execute(
            "UPDATE wallet_scans SET completed=?, summary=? WHERE id=?",
            (clock(), canonical(summary), scan_id),
        )
    return summary


def report(j, top=20):
    """Return latest per-wallet scoring summary, separating realized vs unsettled metrics."""
    rows = j.db.execute(
        """
        SELECT ws.*
        FROM wallet_scores ws
        INNER JOIN (
            SELECT wallet, MAX(scored_at) AS max_at, MAX(id) AS max_id
            FROM wallet_scores
            GROUP BY wallet
        ) latest
          ON ws.wallet = latest.wallet AND ws.id = latest.max_id
        ORDER BY
          CASE WHEN ws.status='ranked' THEN 0 ELSE 1 END ASC,
          ws.composite_score DESC,
          ws.wallet ASC
        """
    ).fetchall()
    status_counts = Counter(r["status"] for r in rows)
    ranked = []
    for r in rows:
        if r["status"] != "ranked":
            continue
        d = json.loads(r["data"])
        ranked.append({
            "wallet": r["wallet"],
            "composite_score": r["composite_score"],
            "realized_net_roi": r["realized_net_roi"],
            "shrunk_net_roi": d.get("shrunk_net_roi"),
            "recency_weighted_roi": d.get("recency_weighted_roi"),
            "realized_net_pnl": d.get("realized_net_pnl"),
            "realized_conditions": d.get("realized_condition_count"),
            "valid_trades": d.get("valid_trade_count"),
            "confidence": d.get("confidence"),
            "copyability_score": d.get("copyability_score"),
            "max_drawdown_pct": d.get("max_drawdown_pct"),
            "unsettled_notional": r["unsettled_notional"],
            "stale_wallet": d.get("stale_wallet"),
            "discovery_source": d.get("discovery_source"),
        })
        if len(ranked) >= top:
            break
    scan_count = j.db.execute("SELECT count(*) FROM wallet_scans").fetchone()[0]
    total_trades = j.db.execute("SELECT count(*) FROM wallet_trades").fetchone()[0]
    verified_payouts = j.db.execute("SELECT count(*) FROM wallet_payouts").fetchone()[0]
    return {
        "mode": "PAPER_SMART_MONEY_DIAGNOSTIC",
        "scan_count": scan_count,
        "observed_wallets": len(rows),
        "stored_trades": total_trades,
        "verified_payouts": verified_payouts,
        "status_counts": dict(status_counts),
        "top_ranked": ranked,
        "note": (
            "Research-only scoring diagnostic; not financial advice or a live trading account. "
            "Leaderboard-sourced candidates carry inherent survivorship bias toward past winners. "
            "Unsettled positions and fractional payouts are excluded from realized ROI, win rate, "
            "and realized drawdown. Fee fallback assumptions apply when market schedules are absent."
        ),
    }


def _discover_candidates(limit):
    from main import leaderboard, recent_trades
    candidates = []
    for row in leaderboard(limit=limit, period="month", sort_by="PNL"):
        w = row.get("proxyWallet") or row.get("wallet") or row.get("user_id")
        if w:
            candidates.append({"wallet": w, "name": row.get("userName") or row.get("name") or row.get("user_name"), "source": "leaderboard"})
    for tr in recent_trades(limit=max(limit, 100), min_usd=1000):
        w = tr.get("proxy_wallet") or tr.get("wallet")
        if w:
            candidates.append({"wallet": w, "name": tr.get("name") or tr.get("pseudonym"), "source": "recent_trades"})
    return candidates


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "report"])
    p.add_argument("--db", default="smart-money.sqlite3")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--trades-limit", type=int, default=500)
    p.add_argument("--min-trades", type=int, default=DEFAULT_MIN_TRADES)
    p.add_argument("--min-conditions", type=int, default=DEFAULT_MIN_CONDITIONS)
    p.add_argument("--copy-notional", type=str, default=str(DEFAULT_COPY_NOTIONAL))
    p.add_argument("--latency", type=int, default=5)
    p.add_argument("--fee-bps", type=str, default=str(DEFAULT_FEE_BPS))
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--cycles", type=int)
    a = p.parse_args()
    if (
        not 1 <= a.limit <= 500
        or not 1 <= a.trades_limit <= 5000
        or not 1 <= a.min_trades <= 1000
        or not 1 <= a.min_conditions <= 500
        or not 0 <= a.latency <= 300
        or not 15 <= a.interval <= 3600
        or not 1 <= a.top <= 200
        or (a.cycles is not None and a.cycles <= 0)
    ):
        p.error("invalid smart money configuration")
    copy_notional = decimal(a.copy_notional)
    fee_bps = decimal(a.fee_bps)
    if copy_notional <= 0 or not (0 <= fee_bps <= 10000):
        p.error("invalid copy notional or fee bps")
    if a.action == "report" and not Path(a.db).is_file():
        p.error("no smart money research database yet")
    with Journal(a.db) as j:
        if a.action == "report":
            print(json.dumps(report(j, top=a.top), indent=2))
            return
        from main import fetch
        api = PublicData(fetch)
        n = 0
        while a.cycles is None or n < a.cycles:
            start = time.time()
            tick = time.monotonic()
            n += 1
            try:
                candidates = _discover_candidates(a.limit)
                r = scan(
                    j, api, candidates, trades_limit=a.trades_limit,
                    min_trades=a.min_trades, min_conditions=a.min_conditions,
                    copy_notional=copy_notional, latency_seconds=a.latency,
                    fee_bps=fee_bps,
                )
            except Exception as exc:
                r = {"mode": "PAPER_SMART_MONEY_DIAGNOSTIC", "error": str(exc)}
                j.scan(start, time.time(), r)
            print(json.dumps(dict(r, cycle=n), separators=(",", ":")), flush=True)
            if a.cycles is not None and n >= a.cycles:
                break
            time.sleep(max(0, a.interval - (time.monotonic() - tick)))


if __name__ == "__main__":
    main()
