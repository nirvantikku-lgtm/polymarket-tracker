"""Opt-in v0.14 paper-only execution-quality and matched-event research.

This module is isolated from live services and strategy ledgers. It accepts only
public-book adapters supplied by the caller, never submits orders, and never
changes existing strategy thresholds or registered studies.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

from research import canonical, decimal, epoch, fee_amount, levels, validate_book

MODEL_VERSION = "v0.14-execution-research"
STRATEGIES = ("Control", "Moderate", "Experimental")
RETRY_DELAYS_SECONDS = (1, 2, 4)
PRE_EVENT_WINDOWS_MINUTES = (60, 15, 5, 1)


def utc_epoch(value):
    """Accept an explicit UTC ISO string or Unix epoch; reject naive timestamps."""
    if isinstance(value, str) and ("T" in value or value.endswith("Z")):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None or dt.utcoffset() is None or dt.utcoffset().total_seconds() != 0:
                return None
            return dt.timestamp()
        except (ValueError, OverflowError):
            return None
    return epoch(value)


def _book_fingerprint(book):
    return hashlib.sha256(canonical({
        "asset_id": book.get("asset_id"), "market": book.get("market"),
        "timestamp": book.get("timestamp"), "bids": book.get("bids"), "asks": book.get("asks"),
    }).encode()).hexdigest()


def refresh_quote_after_latency(api, assets, condition_id, *, signal_at, latency_seconds,
                                now_fn=time.time, sleep_fn=time.sleep, max_age=5,
                                retry_delays=RETRY_DELAYS_SECONDS, validate_fn=None,
                                signal_books=None, unchanged_is_rejection=True):
    """Fetch paired fresh public books after modeled latency with bounded retries.

    `validate_fn`, if supplied, must preserve caller's original identity, fee,
    price, exposure, and depth safeguards. A quote set identical to the signal
    books is distinguished from network failure and is not counted as recovered.
    """
    target = float(signal_at) + float(latency_seconds)
    previous_hashes = ([_book_fingerprint(signal_books[str(a)]) for a in assets]
                       if isinstance(signal_books, dict) and all(str(a) in signal_books for a in assets)
                       else None)
    initial_fingerprints = previous_hashes
    had_rejection = False
    last_reason = "no retry attempted"
    total_wait = 0.0
    for retry_index, wait_seconds in enumerate((0,) + tuple(retry_delays)):
        if wait_seconds:
            sleep_fn(wait_seconds)
            total_wait += wait_seconds
        requested_at = now_fn()
        try:
            raw_map = api.books(list(assets))
        except Exception as exc:
            last_reason = "network failure: " + type(exc).__name__
            had_rejection = True
            continue
        received_at = now_fn()
        if received_at < target:
            last_reason = "receipt precedes modeled latency"
            had_rejection = True
            continue
        if not isinstance(raw_map, dict) or any(str(asset) not in raw_map for asset in assets):
            last_reason = "book response missing one or more assets"
            continue
        checked = {}
        stamps = []
        try:
            for asset in assets:
                raw = raw_map[str(asset)]
                source_at = utc_epoch(raw.get("timestamp"))
                if source_at is None:
                    raise ValueError("missing or invalid UTC source timestamp")
                if source_at > received_at + 1:
                    raise ValueError("future book timestamp")
                bids, asks = validate_book(raw, str(asset), condition_id, received_at, max_age=max_age)
                if source_at < target:
                    raise ValueError("source quote predates modeled latency")
                stamps.append(source_at)
                checked[str(asset)] = {"raw": raw, "bids": bids, "asks": asks, "source_at": source_at,
                                       "received_at": received_at}
            if validate_fn:
                validate_fn(checked)
        except Exception as exc:
            last_reason = str(exc) or type(exc).__name__
            had_rejection = True
            continue
        hashes = [_book_fingerprint(checked[str(a)]["raw"]) for a in assets]
        if previous_hashes is not None and hashes == previous_hashes:
            last_reason = "unchanged book snapshot"
            had_rejection = True
            if unchanged_is_rejection:
                continue
        source_at = min(stamps)
        quote_age = max(0.0, received_at - source_at)
        net_latency = max(0.0, received_at - float(signal_at))
        recovered = had_rejection and (initial_fingerprints is None or hashes != initial_fingerprints or last_reason != "unchanged book snapshot")
        return {"status": "recovered" if recovered else "fresh", "books": checked,
                "source_timestamp": source_at, "receipt_timestamp": received_at,
                "network_latency_seconds": net_latency, "quote_age_seconds": quote_age,
                "retry_count": retry_index, "retry_wait_seconds": total_wait,
                "rejection_reason": None, "unchanged_snapshot": False}
    unchanged = last_reason == "unchanged book snapshot"
    return {"status": "rejected", "books": {}, "source_timestamp": None,
            "receipt_timestamp": now_fn(), "network_latency_seconds": None,
            "quote_age_seconds": None, "retry_count": len(tuple(retry_delays)) + 1,
            "retry_wait_seconds": total_wait, "rejection_reason": last_reason,
            "unchanged_snapshot": unchanged,
            "failure_kind": "unchanged_snapshot" if unchanged else "network_or_data_failure"}


SCHEMA = """
CREATE TABLE IF NOT EXISTS execution_runs (
 id INTEGER PRIMARY KEY, started_at REAL NOT NULL, model_version TEXT NOT NULL,
 config_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow_comparisons (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES execution_runs(id),
 event_id TEXT NOT NULL, market_id TEXT NOT NULL, event_timestamp REAL NOT NULL,
 strategy TEXT NOT NULL, decision TEXT NOT NULL, original_decision TEXT NOT NULL DEFAULT 'REJECT', outcome TEXT, probability REAL,
 market_baseline REAL, model_edge REAL, net_edge REAL, rejection_reason TEXT,
 quote_source_timestamp REAL, quote_receipt_timestamp REAL, network_latency REAL,
 quote_age REAL, retry_count INTEGER NOT NULL, unchanged_book INTEGER NOT NULL,
 shares TEXT, cost TEXT, fees TEXT, slippage TEXT, payload TEXT NOT NULL,
 UNIQUE(run_id,event_id,strategy)
);
CREATE INDEX IF NOT EXISTS shadow_comparisons_event ON shadow_comparisons(event_id,strategy);
CREATE TABLE IF NOT EXISTS closing_proxies (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES execution_runs(id),
 event_id TEXT NOT NULL, market_id TEXT NOT NULL, scheduled_start REAL NOT NULL,
 sampled_at REAL NOT NULL, window_minutes INTEGER NOT NULL, outcome TEXT NOT NULL,
 asset_id TEXT NOT NULL, source_timestamp REAL NOT NULL, receipt_timestamp REAL NOT NULL,
 best_bid TEXT NOT NULL, executable_bid_shares TEXT NOT NULL, executable_exit_value TEXT,
 fee_paid TEXT, status TEXT NOT NULL, reason TEXT,
 UNIQUE(run_id,event_id,outcome,window_minutes)
);
"""


class ExecutionResearchStore:
    """Separate WAL research store; never points at or writes strategy ledgers."""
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
        # Backward-compatible execution research migration.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {
                r[1] for r in self.db.execute(
                    "PRAGMA table_info(shadow_comparisons)"
                )
            }
            if "original_decision" not in columns:
                self.db.execute(
                    "ALTER TABLE shadow_comparisons "
                    "ADD COLUMN original_decision TEXT"
                )


    def close(self): self.db.close()
    def __enter__(self): return self
    def __exit__(self, *_): self.close()

    def create_run(self, config, started_at=None):
        started_at = time.time() if started_at is None else float(started_at)
        with self.db:
            cur = self.db.execute("INSERT INTO execution_runs(started_at,model_version,config_json) VALUES(?,?,?)",
                                  (started_at, MODEL_VERSION, canonical(config)))
        return cur.lastrowid

    def record_comparisons(self, run_id, event_id, market_id, event_timestamp, signals):
        ts = utc_epoch(event_timestamp)
        if ts is None:
            raise ValueError("event timestamp must be valid UTC")
        if not isinstance(signals, dict) or set(signals) != set(STRATEGIES):
            raise ValueError("comparison requires Control, Moderate, and Experimental signals")
        prepared = []
        for strategy in STRATEGIES:
            signal = signals[strategy]
            decision = str(signal.get("decision", "REJECT")).upper()
            if decision not in ("ALLOW", "REJECT", "NO_SIGNAL"):
                decision = "REJECT"
            item_ts = utc_epoch(signal.get("timestamp", event_timestamp))
            if item_ts is None or item_ts != ts:
                raise ValueError("all strategy signals must use identical valid UTC event timestamp")
            prepared.append((strategy, decision, signal))
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for strategy, decision, signal in prepared:
                self.db.execute("""INSERT INTO shadow_comparisons
                    (run_id,event_id,market_id,event_timestamp,strategy,decision,original_decision,outcome,probability,
                     market_baseline,model_edge,net_edge,rejection_reason,quote_source_timestamp,
                     quote_receipt_timestamp,network_latency,quote_age,retry_count,unchanged_book,
                     shares,cost,fees,slippage,payload)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (run_id, str(event_id), str(market_id), ts, strategy, decision,
                     str(signal.get("original_decision", decision)).upper(), signal.get("outcome"), _optional_float(signal.get("probability")),
                     _optional_float(signal.get("market_baseline")), _optional_float(signal.get("model_edge")),
                     _optional_float(signal.get("net_edge")), signal.get("rejection_reason"),
                     _optional_float(signal.get("quote_source_timestamp")),
                     _optional_float(signal.get("quote_receipt_timestamp")),
                     _optional_float(signal.get("network_latency_seconds")),
                     _optional_float(signal.get("quote_age_seconds")), int(signal.get("retry_count", 0)),
                     int(bool(signal.get("unchanged_book", False))), signal.get("shares"),signal.get("cost"),
                     signal.get("fees"),signal.get("slippage"),canonical({k:v for k,v in signal.items() if k not in ("api_key","token","secret")})))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def integrity_check(self): return [r[0] for r in self.db.execute("PRAGMA integrity_check")]


def _optional_float(value):
    if value is None: return None
    n=float(value)
    if not math.isfinite(n): raise ValueError("nonfinite numeric field")
    return n


def record_closing_proxy(store, run_id, *, event_id, market_id, scheduled_start,
                         sampled_at, outcome, asset_id, condition_id, book,
                         target_shares, fee_model, max_age=5, window_tolerance_seconds=30):
    """Persist scheduled pre-event executable-bid snapshots as closing proxies."""
    start=utc_epoch(scheduled_start); sampled=utc_epoch(sampled_at)
    if start is None or sampled is None: return {"status":"rejected","reason":"invalid UTC time"}
    remaining=start-sampled
    window=min(PRE_EVENT_WINDOWS_MINUTES,key=lambda w:abs(remaining-w*60))
    if abs(remaining-window*60)>window_tolerance_seconds:
        return {"status":"rejected","reason":"outside pre-event sample windows"}
    try:
        received=sampled
        bids,asks=validate_book(book,asset_id,condition_id,received,max_age=max_age)
        source=utc_epoch(book.get("timestamp"))
        if source is None or source>received or received-source>max_age:
            raise ValueError("stale or invalid source timestamp")
        remaining_qty=decimal(target_shares); proceeds=fees=D(0); first_bid=bids[0][0]; depth=D(0)
        for price,available in bids:
            take=min(remaining_qty,available)
            depth+=take
            if take:
                proceeds+=price*take
                fees+=fee_amount(price,take,fee_model)
                remaining_qty-=take
            if remaining_qty<=0: break
        status="recorded" if remaining_qty<=0 else "insufficient_depth"
        value=str(proceeds-fees) if status=="recorded" else None
        with store.db:
            store.db.execute("""INSERT OR REPLACE INTO closing_proxies
              (run_id,event_id,market_id,scheduled_start,sampled_at,window_minutes,outcome,asset_id,
               source_timestamp,receipt_timestamp,best_bid,executable_bid_shares,executable_exit_value,
               fee_paid,status,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (run_id,str(event_id),str(market_id),start,sampled,window,str(outcome),str(asset_id),
               source,received,str(first_bid),str(depth),value,str(fees),status,
               "closing-line proxy only; not verified final market close"))
        return {"status":status,"window_minutes":window,"executable_exit_value":value,"fee_paid":str(fees)}
    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
        return {"status":"rejected","reason":str(exc)}


def _event_metrics(rows, probability_key, outcome_key="outcome"):
    usable=[r for r in rows if r["decision"]=="ALLOW" and r.get(probability_key) is not None and r.get(outcome_key) in ("YES","NO")]
    if not usable: return {"n":0,"brier":None,"log_loss":None}
    ys=[1.0 if r[outcome_key]=="YES" else 0.0 for r in usable]
    ps=[float(r[probability_key]) for r in usable]
    clipped = [max(1e-9, min(1 - 1e-9, p)) for p in ps]
    losses = [-(y * math.log(p) + (1 - y) * math.log(1 - p)) for p, y in zip(clipped, ys)]
    return {"n":len(usable), "brier":sum((p-y)**2 for p,y in zip(ps,ys))/len(ps),
            "log_loss":sum(losses)/len(losses)}


def report_execution_quality(store):
    decisions=[dict(r) for r in store.db.execute("SELECT * FROM shadow_comparisons ORDER BY event_timestamp,event_id,strategy")]
    by_status=Counter(r["decision"] for r in decisions)
    reasons=Counter(r["rejection_reason"] or "unspecified" for r in decisions if r["decision"]!="ALLOW")
    recovered=sum(r["retry_count"]>0 and r["decision"]=="ALLOW" for r in decisions)
    unchanged=sum(r["unchanged_book"] for r in decisions)
    latencies=[r["network_latency"] for r in decisions if r["network_latency"] is not None]
    slips=[]
    for r in decisions:
        try:
            data=json.loads(r["payload"])
            if data.get("slippage_points") is not None: slips.append(float(data["slippage_points"]))
        except (TypeError,ValueError,json.JSONDecodeError): pass
    events={}
    for r in decisions: events.setdefault(r["event_id"],{})[r["strategy"]]=r
    matched={}
    for s in STRATEGIES:
        paired=[]
        for event in events.values():
            if all(n in event for n in STRATEGIES):
                current=event[s]
                paired.append(current)
        matched[s]={"identical_event_count":len(paired),"allow_count":sum(r["decision"]=="ALLOW" for r in paired),
                    "rejected_opportunities":sum(r["decision"]!="ALLOW" for r in paired),
                    "model_accuracy":_event_metrics(paired,"probability"),
                    "market_baseline_accuracy":_event_metrics(paired,"market_baseline")}
    closes=list(store.db.execute("SELECT window_minutes,status,count(*) AS n FROM closing_proxies GROUP BY window_minutes,status"))
    close_counts={f"{r['window_minutes']}m_{r['status']}":r['n'] for r in closes}
    return {"mode":"PAPER_EXECUTION_QUALITY_RESEARCH","decisions":len(decisions),
            "decision_counts":dict(by_status),"rejection_reasons":dict(reasons),
            "recovered_after_retry":recovered,"unchanged_book_results":unchanged,
            "mean_network_latency_seconds":sum(latencies)/len(latencies) if latencies else None,
            "mean_recorded_slippage_points":sum(slips)/len(slips) if slips else None,
            "matched_event_comparison":matched,"closing_proxy_counts":close_counts,
            "note":"Separate opt-in v0.14 research store. Rejected decisions are retained; no fills are forced. Closing samples are proxies, not true closes."}
