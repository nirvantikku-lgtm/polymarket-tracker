"""Replay first decisions on the same event, with identical quote and fee rules."""

import argparse
from typing import TypedDict
import json
from collections import defaultdict, Counter
from decimal import Decimal as D
from arb_lab import exact_fill
from data.snapshots import load, evidence
from research import levels, decimal
from replay import later_quote
from strategies.signals import decisions
from strategy_audit import _bootstrap_event_roi


class ReplayResult(TypedDict, total=False):
    status: str
    cost: float
    pnl: float
    entered: float
    exited: float
    event_id: str
    settled: bool


def leg(rows, a, fee, latency, horizon) -> ReplayResult:
    entry = later_quote(rows, a, a["sampled_at"] + latency, 10)
    if entry is None:
        return {"status": "entry_missing"}
    try:
        buy = exact_fill(
            levels(json.loads(entry["raw_book"]), "asks"), 5, fee, decimal(a["ask"]) + D(".01")
        )
    except ValueError:
        return {"status": "entry_rejected"}
    result: ReplayResult = {"cost": float(buy["cash"]), "entered": entry["sampled_at"]}
    exit_row = later_quote(rows, entry, entry["sampled_at"] + horizon, 15)
    if exit_row is None:
        return {**result, "status": "exit_missing"}
    try:
        sell = exact_fill(levels(json.loads(exit_row["raw_book"]), "bids"), 5, fee, D(0), False)
    except ValueError:
        return {**result, "status": "exit_rejected"}
    return {
        **result,
        "status": "closed",
        "pnl": float(D(sell["cash"]) - D(buy["cash"])),
        "exited": exit_row["sampled_at"],
    }


def compare(rows, pairs, signals, fee_bps=100, latency=5, horizon=15):
    if not (0 <= fee_bps <= 1000 and 1 <= latency <= 60 and 5 <= horizon <= 3600):
        raise ValueError("invalid assumptions")
    fee = {"kind": "flat", "rate": str(D(fee_bps) / 10000)}
    books = defaultdict(list)
    by_time = {}
    for r in sorted(rows, key=lambda r: (r["sampled_at"], r["id"])):
        books[r["asset_id"]].append(r)
        by_time[r["asset_id"], r["sampled_at"]] = r
    results: defaultdict[str, list[ReplayResult]] = defaultdict(list)
    skipped: Counter[str] = Counter()
    seen = set()
    for asset, quotes in books.items():
        first = quotes[0]
        event = first["event_id"]
        if asset in pairs.values() or event in seen:
            continue
        seen.add(event)
        a = later_quote(quotes, first, first["sampled_at"] + 15, 5)
        if not a:
            skipped["missing_lookback"] += 1
            continue
        other = by_time.get((pairs.get(asset), a["sampled_at"]))
        if other and (other["condition_id"] != a["condition_id"] or other["event_id"] != event):
            other = None
        flags = decisions(a, first, other, signals)
        trade = leg(quotes, a, fee, latency, horizon)
        for name, flag in flags.items():
            result: ReplayResult
            if flag is None:
                result = {"status": "missing_signal"}
            elif not flag:
                result = {"status": "abstained"}
            elif name != "paired_arb":
                result = trade
            else:
                assert other is not None
                second = leg(books[other["asset_id"]], other, fee, latency, horizon)
                if not trade.get("entered") or trade.get("entered") != second.get("entered"):
                    result = {"status": "pair_entry_unmatched"}
                else:
                    cost = trade["cost"] + second["cost"]
                    if cost >= 5:
                        result = {"status": "no_net_edge"}
                    elif not trade.get("exited") or trade.get("exited") != second.get("exited"):
                        result = dict(status="pair_exit_unmatched", cost=cost)
                    else:
                        result = dict(status="closed", cost=cost, pnl=trade["pnl"] + second["pnl"])
            results[name].append(
                {**result, "event_id": event, "settled": result["status"] == "closed"}
            )
    output = {}
    baseline = {r["event_id"]: r for r in results["market"] if r["settled"]}
    for name, attempts in results.items():
        done = [r for r in attempts if r["settled"]]
        cost = sum(r["cost"] for r in done)
        pnl = sum(r["pnl"] for r in done)
        matched = [baseline[r["event_id"]] for r in done]
        # On the same entry, single-leg fills are identical by design. Compare selection
        # against always entering, with abstentions worth zero only when inputs exist.
        evaluable = [
            r
            for r in attempts
            if r["event_id"] in baseline and r["status"] in ("closed", "abstained", "no_net_edge")
        ]
        excess = [r.get("pnl", 0) - baseline[r["event_id"]]["pnl"] for r in evaluable]
        output[name] = dict(
            evaluable_events=len(evaluable),
            incremental_pnl_per_event=sum(excess) / len(excess) if excess else None,
            outcomes=dict(Counter(r["status"] for r in attempts)),
            closed=len(done),
            pnl=pnl if done else None,
            roi=pnl / cost if cost else None,
            matched_market_roi=sum(r["pnl"] for r in matched) / sum(r["cost"] for r in matched)
            if matched
            else None,
            unpriced_cost=sum(r.get("cost", 0) for r in attempts if not r["settled"]),
            roi_ci=_bootstrap_event_roi(done)["ci95"],
        )
    return dict(
        events=len(seen),
        skipped=dict(skipped),
        strategies=output,
        fee_bps=fee_bps,
        latency=latency,
        horizon=horizon,
        shares_per_leg=5,
        mode="DISPLAYED_DEPTH_REPLAY_ONLY",
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="paper.sqlite3")
    p.add_argument("--run", type=int)
    p.add_argument("--evidence")
    p.add_argument("--fee-bps", type=int, default=100)
    p.add_argument("--latency", type=int, default=5)
    p.add_argument("--horizon", type=int, default=15)
    args = p.parse_args()
    run, rows, pairs = load(args.db, args.run)
    print(
        json.dumps(
            dict(
                run=run,
                **compare(
                    rows, pairs, evidence(args.evidence), args.fee_bps, args.latency, args.horizon
                ),
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
