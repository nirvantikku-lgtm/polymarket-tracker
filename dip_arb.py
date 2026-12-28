"""Deterministic paper-only dip/arbitrage simulator. Never places orders."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path

from research import canonical, decimal, fee_amount, fingerprint, validate_book

MODEL_VERSION = "dip-arb-v1-paper"
LEGS = ("YES", "NO")
SHARE_STEP = D("0.01")


def _utc(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None or dt.utcoffset() is None or dt.utcoffset().total_seconds() != 0:
        return None
    return dt.astimezone(timezone.utc).timestamp()


def _bps_model(value, label):
    bps = decimal(value)
    if not 0 <= bps <= 10000:
        raise ValueError(f"{label} must be between 0 and 10000 bps")
    return {"kind": "flat", "rate": str(bps / D(10000))}


def _buy(book, qty, fee_model, slippage_bps):
    remaining = decimal(qty)
    gross = fees = slips = D(0)
    total_qty = remaining
    slip_rate = decimal(slippage_bps) / D(10000)
    for row in book["asks"]:
        price, available = decimal(row["price"]), decimal(row["size"])
        take = min(remaining, available).quantize(SHARE_STEP, rounding=ROUND_DOWN)
        if take <= 0:
            continue
        execution = price * (1 + slip_rate)
        notional = execution * take
        fee = fee_amount(execution, take, fee_model)
        gross += notional
        slips += (execution - price) * take
        fees += fee
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        raise ValueError("insufficient executable ask depth for simulated leg")
    return {"shares": str(total_qty), "gross_cost": str(gross), "fee": str(fees),
            "slippage_cost": str(slips), "total_cost": str(gross + fees),
            "effective_price": str((gross + fees) / total_qty)}


def _sell(book, qty, fee_model, slippage_bps):
    remaining = decimal(qty)
    gross = fees = slips = D(0)
    total_qty = remaining
    slip_rate = decimal(slippage_bps) / D(10000)
    for row in book["bids"]:
        price, available = decimal(row["price"]), decimal(row["size"])
        take = min(remaining, available).quantize(SHARE_STEP, rounding=ROUND_DOWN)
        if take <= 0:
            continue
        execution = price * (1 - slip_rate)
        proceeds = execution * take
        fee = fee_amount(execution, take, fee_model)
        gross += proceeds
        slips += (price - execution) * take
        fees += fee
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        raise ValueError("insufficient executable bid depth for simulated exit")
    return {"shares": str(total_qty), "gross_proceeds": str(gross), "fee": str(fees),
            "slippage_cost": str(slips), "net_proceeds": str(gross - fees)}


SCHEMA = """
CREATE TABLE IF NOT EXISTS dip_arb_runs (
 id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, starting_cash TEXT NOT NULL,
 config_json TEXT NOT NULL, model_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dip_arb_events (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES dip_arb_runs(id),
 timestamp TEXT NOT NULL, market_id TEXT NOT NULL, trigger_reason TEXT NOT NULL,
 entry_prices TEXT NOT NULL, fees TEXT NOT NULL, slippage TEXT NOT NULL,
 leg_status TEXT NOT NULL, exit_or_settlement_pnl TEXT, model_version TEXT NOT NULL,
 details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dip_arb_events_market_time ON dip_arb_events(market_id,timestamp);
"""


class DipArbStore:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def create_run(self, starting_cash, config, timestamp=None):
        timestamp = timestamp or datetime.now(timezone.utc).isoformat()
        with self.db:
            cur = self.db.execute("INSERT INTO dip_arb_runs(started_at,starting_cash,config_json,model_version) VALUES(?,?,?,?)",
                                  (timestamp, str(starting_cash), canonical(config), MODEL_VERSION))
        return cur.lastrowid

    def event(self, run_id, timestamp, market_id, trigger_reason, entry_prices,
              fees, slippage, leg_status, pnl, details):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self.db.execute("""INSERT INTO dip_arb_events
                (run_id,timestamp,market_id,trigger_reason,entry_prices,fees,slippage,
                 leg_status,exit_or_settlement_pnl,model_version,details_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, timestamp, market_id, trigger_reason, canonical(entry_prices),
                 canonical(fees), canonical(slippage), leg_status,
                 str(pnl) if pnl is not None else None, MODEL_VERSION, canonical(details)))
            self.db.execute("COMMIT")
            return cur.lastrowid
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def integrity_check(self):
        return [r[0] for r in self.db.execute("PRAGMA integrity_check")]


class DipArbSimulator:
    """Virtual-cash DipArb simulator driven only by supplied public snapshots."""
    def __init__(self, store, *, starting_cash=1000, quantity=5, dip_threshold=0.05,
                 min_pair_edge=0.01, fee_bps=100, slippage_bps=50,
                 leg_timeout_seconds=30, max_book_age_seconds=5, min_depth_notional=1,
                 run_id=None):
        self.store = store
        self.starting_cash = decimal(starting_cash)
        self.cash = self.starting_cash
        self.quantity = decimal(quantity)
        self.dip_threshold = decimal(dip_threshold)
        self.min_pair_edge = decimal(min_pair_edge)
        self.fee_bps = decimal(fee_bps)
        self.slippage_bps = decimal(slippage_bps)
        self.fee_model = _bps_model(self.fee_bps, "fee")
        _bps_model(self.slippage_bps, "slippage")
        self.timeout = float(leg_timeout_seconds)
        self.max_book_age = float(max_book_age_seconds)
        self.min_depth_notional = decimal(min_depth_notional)
        if self.starting_cash <= 0 or self.quantity <= 0 or self.dip_threshold < 0 or self.min_pair_edge < 0:
            raise ValueError("invalid simulator configuration")
        if self.timeout <= 0 or self.max_book_age <= 0 or self.min_depth_notional <= 0:
            raise ValueError("timeout, book age, and minimum depth must be positive")
        config = {"starting_cash": str(self.starting_cash), "quantity": str(self.quantity),
                  "dip_threshold": str(self.dip_threshold), "min_pair_edge": str(self.min_pair_edge),
                  "fee_bps": str(self.fee_bps), "slippage_bps": str(self.slippage_bps),
                  "leg_timeout_seconds": self.timeout, "max_book_age_seconds": self.max_book_age,
                  "min_depth_notional": str(self.min_depth_notional)}
        self.run_id = run_id or store.create_run(self.starting_cash, config)
        self.positions = []
        self.last_market_timestamp = {}
        self.last_book_timestamp = {}
        self.realized_pnl = D(0)
        self.peak_equity = self.starting_cash
        self.max_drawdown = D(0)
        self.events = []

    def _snapshot_books(self, snapshot, at):
        market_id = str(snapshot.get("market_id") or "")
        condition = str(snapshot.get("condition_id") or "")
        books = snapshot.get("books")
        if not market_id or not condition or not isinstance(books, dict):
            raise ValueError("missing market identity or books")
        validated = {}
        for leg in LEGS:
            raw = books.get(leg)
            if not isinstance(raw, dict):
                raise ValueError(f"missing {leg} order book")
            asset = str(raw.get("asset_id") or "")
            bids, asks = validate_book(raw, asset, condition, at, max_age=self.max_book_age)
            stamp = _book_utc(raw.get("timestamp"))
            key = (market_id, leg)
            previous = self.last_book_timestamp.get(key)
            if previous is not None and stamp <= previous:
                raise ValueError(f"out-of-order {leg} book snapshot")
            if stamp > at:
                raise ValueError(f"future {leg} book snapshot")
            validated[leg] = {"asset_id": asset, "timestamp": stamp,
                              "bids": [{"price": str(p), "size": str(q)} for p,q in bids],
                              "asks": [{"price": str(p), "size": str(q)} for p,q in asks]}
        return market_id, condition, validated

    def _event(self, ts, market_id, reason, entries, fees, slips, status, pnl, details):
        event = {"timestamp": ts, "market_id": market_id, "trigger_reason": reason,
                 "entry_prices": entries, "fees": fees, "slippage": slips,
                 "leg_status": status, "exit_or_settlement_pnl": str(pnl) if pnl is not None else None,
                 "model_version": MODEL_VERSION, "details": details}
        self.store.event(self.run_id, ts, market_id, reason, entries, fees, slips, status, pnl, details)
        self.events.append(event)
        return event

    def _fill_leg(self, leg, book):
        fill = _buy(book, self.quantity, self.fee_model, self.slippage_bps)
        cost = decimal(fill["total_cost"])
        if cost > self.cash:
            raise ValueError("insufficient virtual cash")
        self.cash -= cost
        return fill

    def _pair_candidate(self, a, b):
        cost = decimal(a["total_cost"]) + decimal(b["total_cost"])
        edge = self.quantity - cost
        return edge >= self.min_pair_edge * self.quantity, edge

    def ingest(self, snapshot):
        """Process one timestamped snapshot. Invalid snapshots produce explicit skips."""
        ts_text = snapshot.get("timestamp") if isinstance(snapshot, dict) else None
        ts = _utc(ts_text)
        market_id = str(snapshot.get("market_id") or "") if isinstance(snapshot, dict) else ""
        if ts is None:
            return self._event(str(ts_text or ""), market_id, "invalid timestamp", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": "timestamp must be explicit UTC"})
        if not market_id:
            return self._event(str(ts_text), market_id, "missing market id", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": "market_id required"})
        previous = self.last_market_timestamp.get(market_id)
        if previous is not None and ts <= previous:
            return self._event(ts_text, market_id, "out-of-order market snapshot", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": "market snapshot timestamp is not strictly increasing"})
        try:
            market_id, condition, books = self._snapshot_books(snapshot, ts)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            return self._event(ts_text, market_id, "invalid executable books", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": str(exc)})
        # Commit observation order only after both legs pass all freshness/identity checks.
        self.last_market_timestamp[market_id] = ts
        for leg, book in books.items():
            self.last_book_timestamp[(market_id, leg)] = book["timestamp"]
        refs = snapshot.get("reference_prices")
        if not isinstance(refs, dict):
            return self._event(ts_text, market_id, "missing fair-value reference", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": "reference_prices required"})

        pending = next((p for p in self.positions if p["market_id"] == market_id and p["status"] == "LEG_A_OPEN"), None)
        if pending:
            return self._advance_unhedged(pending, books, ts_text, ts)

        try:
            costs = {leg: _buy(books[leg], self.quantity, self.fee_model, self.slippage_bps)
                     for leg in LEGS}
        except ValueError as exc:
            return self._event(ts_text, market_id, "NO_SIGNAL: insufficient depth", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": str(exc)})
        paired_ok, pair_edge = self._pair_candidate(costs["YES"], costs["NO"])
        dip_legs = []
        for leg in LEGS:
            try:
                fair = decimal(refs.get(leg))
                if not 0 < fair < 1:
                    continue
                if decimal(costs[leg]["effective_price"]) <= fair - self.dip_threshold:
                    dip_legs.append(leg)
            except ValueError:
                continue
        if not paired_ok and not dip_legs:
            return self._event(ts_text, market_id, "no dip or paired edge", {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": "neither executable dip nor post-cost pair threshold passed",
                                "pair_edge": str(pair_edge)})
        if paired_ok:
            trigger = "paired cost below one after fees and slippage"
            first_leg = min(LEGS, key=lambda leg: decimal(costs[leg]["total_cost"]))
        else:
            first_leg = dip_legs[0]
            trigger = f"{first_leg} executable dip below reference"
        try:
            first_fill = self._fill_leg(first_leg, books[first_leg])
        except ValueError as exc:
            return self._event(ts_text, market_id, trigger, {}, {}, {}, "NO_SIGNAL", None,
                               {"reason": str(exc)})
        position = {"market_id": market_id, "condition_id": condition, "status": "LEG_A_OPEN",
                    "first_leg": first_leg, "first_fill": first_fill, "first_cost": decimal(first_fill["total_cost"]),
                    "opened_at": ts, "trigger_reason": trigger, "entry_prices": {first_leg: first_fill["effective_price"]},
                    "fees": {first_leg: first_fill["fee"]}, "slippage": {first_leg: first_fill["slippage_cost"]},
                    "shares": self.quantity, "realized_pnl": D(0)}
        self.positions.append(position)
        if paired_ok:
            second_leg = "NO" if first_leg == "YES" else "YES"
            try:
                second_fill = self._fill_leg(second_leg, books[second_leg])
                position["second_leg"] = second_leg
                position["second_fill"] = second_fill
                position["second_cost"] = decimal(second_fill["total_cost"])
                position["entry_prices"][second_leg] = second_fill["effective_price"]
                position["fees"][second_leg] = second_fill["fee"]
                position["slippage"][second_leg] = second_fill["slippage_cost"]
                position["status"] = "PAIRED_OPEN"
                pnl = self.quantity - position["first_cost"] - position["second_cost"]
                return self._event(ts_text, market_id, trigger, position["entry_prices"], position["fees"],
                                   position["slippage"], "PAIRED_OPEN", pnl,
                                   {"pair_edge": str(pnl), "cash_after": str(self.cash)})
            except ValueError as exc:
                self.cash += position["first_cost"]
                self.positions.remove(position)
                return self._event(ts_text, market_id, trigger, {}, {}, {}, "NO_SIGNAL", None,
                                   {"reason": str(exc), "cash_after": str(self.cash)})
        return self._event(ts_text, market_id, trigger, position["entry_prices"], position["fees"],
                           position["slippage"], "LEG_A_OPEN", None,
                           {"reason": "pair not yet executable; bounded hedge window started", "cash_after": str(self.cash)})

    def _advance_unhedged(self, position, books, ts_text, ts):
        first_leg = position["first_leg"]
        second_leg = "NO" if first_leg == "YES" else "YES"
        try:
            second_fill = _buy(books[second_leg], self.quantity, self.fee_model, self.slippage_bps)
            candidate_cost = position["first_cost"] + decimal(second_fill["total_cost"])
            if candidate_cost <= self.quantity * (1 - self.min_pair_edge):
                if decimal(second_fill["total_cost"]) > self.cash:
                    raise ValueError("insufficient virtual cash for hedge leg")
                self.cash -= decimal(second_fill["total_cost"])
                position["second_leg"] = second_leg
                position["second_fill"] = second_fill
                position["second_cost"] = decimal(second_fill["total_cost"])
                position["entry_prices"][second_leg] = second_fill["effective_price"]
                position["fees"][second_leg] = second_fill["fee"]
                position["slippage"][second_leg] = second_fill["slippage_cost"]
                position["status"] = "PAIRED_OPEN"
                pnl = self.quantity - candidate_cost
                return self._event(ts_text, position["market_id"], "delayed hedge within net-cost bound",
                                   position["entry_prices"], position["fees"], position["slippage"],
                                   "PAIRED_OPEN", pnl, {"pair_edge": str(pnl), "cash_after": str(self.cash)})
        except ValueError:
            pass
        if ts - position["opened_at"] >= self.timeout:
            try:
                exit_fill = _sell(books[first_leg], self.quantity, self.fee_model, self.slippage_bps)
                pnl = decimal(exit_fill["net_proceeds"]) - position["first_cost"]
                self.cash += decimal(exit_fill["net_proceeds"])
                self.realized_pnl += pnl
                position["status"] = "UNHEDGED_STOP_OUT"
                position["realized_pnl"] = pnl
                position["exit_fill"] = exit_fill
                self._event(ts_text, position["market_id"], "unhedged leg timeout stop-out",
                            position["entry_prices"], {**position["fees"], "exit": exit_fill["fee"]},
                            {**position["slippage"], "exit": exit_fill["slippage_cost"]},
                            "UNHEDGED_STOP_OUT", pnl, {"exit_fill": exit_fill, "cash_after": str(self.cash)})
                return self.events[-1]
            except ValueError as exc:
                loss = -position["first_cost"]
                self.realized_pnl += loss
                position["status"] = "UNHEDGED_UNPRICED_STOP_OUT"
                position["realized_pnl"] = loss
                self._event(ts_text, position["market_id"], "unhedged leg timeout; no executable exit depth",
                            position["entry_prices"], position["fees"], position["slippage"],
                            "UNHEDGED_UNPRICED_STOP_OUT", loss,
                            {"reason": str(exc), "cash_after": str(self.cash)})
                return self.events[-1]
        return self._event(ts_text, position["market_id"], "waiting for hedge leg",
                           position["entry_prices"], position["fees"], position["slippage"],
                           "LEG_A_OPEN", None, {"seconds_open": ts - position["opened_at"], "cash_after": str(self.cash)})

    def unrealized_pnl(self, snapshot):
        ts = _utc(snapshot.get("timestamp"))
        if ts is None:
            return None
        try:
            _, _, books = self._snapshot_books(snapshot, ts)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return None
        total = D(0)
        for position in self.positions:
            if position["status"] not in ("LEG_A_OPEN", "PAIRED_OPEN"):
                continue
            legs = [position["first_leg"]]
            if position["status"] == "PAIRED_OPEN":
                legs.append(position["second_leg"])
            value = D(0)
            try:
                for leg in legs:
                    value += decimal(_sell(books[leg], self.quantity, self.fee_model, self.slippage_bps)["net_proceeds"])
            except ValueError:
                return None
            costs = position["first_cost"] + position.get("second_cost", D(0))
            total += value - costs
        return total

    def metrics(self, snapshot=None):
        open_positions = [p for p in self.positions if p["status"] in ("LEG_A_OPEN", "PAIRED_OPEN")]
        locked = sum((p["first_cost"] + p.get("second_cost", D(0)) for p in open_positions), D(0))
        unrealized = self.unrealized_pnl(snapshot) if snapshot else None
        priced_equity = self.cash + locked + unrealized if unrealized is not None else None
        if priced_equity is not None:
            if priced_equity > self.peak_equity:
                self.peak_equity = priced_equity
            self.max_drawdown = max(self.max_drawdown, self.peak_equity - priced_equity)
        attempts = len([e for e in self.events if e["trigger_reason"] != "no dip or paired edge"])
        filled = len([p for p in self.positions if p["status"] != "NO_SIGNAL"])
        return {"starting_virtual_cash": str(self.starting_cash), "available_cash": str(self.cash),
                "open_positions": len(open_positions), "locked_collateral": str(locked),
                "realized_pnl": str(self.realized_pnl),
                "unrealized_pnl": str(unrealized) if unrealized is not None else None,
                "equity": str(priced_equity) if priced_equity is not None else None,
                "fill_rate": filled / attempts if attempts else 0.0,
                "max_drawdown": str(self.max_drawdown), "model_version": MODEL_VERSION}


def _book_utc(value):
    """Order-book timestamps must explicitly represent UTC (ISO or epoch seconds)."""
    if isinstance(value, str) and ("T" in value or value.endswith("Z")):
        return _utc(value)
    try:
        n = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(n) or n <= 0:
        return None
    return n / 1000 if n > 1e11 else n


def run_sequence(snapshots, *, store, **configuration):
    """Replay a finite snapshot iterable deterministically; no networking/loop."""
    simulator = DipArbSimulator(store, **configuration)
    for snapshot in snapshots:
        simulator.ingest(snapshot)
    return simulator
