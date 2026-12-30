"""Replay first decisions on the same event, with identical quote and fee rules."""

import argparse
from typing import TypedDict
import json
from collections import defaultdict, Counter
from decimal import Decimal as D, ROUND_CEILING, ROUND_DOWN
from arb_lab import exact_fill
from data.snapshots import load, evidence
from research import decimal, fee_unit, levels
from replay import later_quote
from strategies.signals import decisions
from strategy_audit import _bootstrap_event_roi

SHARE_STEP = D("0.01")
MAX_PAIR_SKEW_SECONDS = 2.0


class ReplayResult(TypedDict, total=False):
    status: str
    cost: float
    shares: float
    pnl: float
    entered: float
    entry_source_at: float
    exited: float
    exit_source_at: float
    event_id: str
    settled: bool


def _resolve_fee_model(fee_bps=100, fee_model=None):
    if fee_model is not None:
        if not isinstance(fee_model, dict) or fee_model.get("kind") not in ("flat", "curve"):
            raise ValueError("fee_model must specify kind 'flat' or 'curve'")
        # Validate rate bounds via shared research helper.
        fee_unit(D("0.5"), fee_model)
        return {"kind": fee_model["kind"], "rate": str(decimal(fee_model["rate"]))}
    if not (0 <= fee_bps <= 1000):
        raise ValueError("invalid assumptions")
    return {"kind": "flat", "rate": str(D(fee_bps) / 10000)}


def _target_shares(ask_ref, shares, min_shares, min_notional):
    min_s = decimal(min_shares)
    min_n = decimal(min_notional)
    if min_s <= 0 or min_n < 0:
        raise ValueError("invalid minimum order constraints")
    if shares is not None:
        qty = decimal(shares).quantize(SHARE_STEP, rounding=ROUND_DOWN)
        if qty <= 0:
            raise ValueError("invalid share size")
        return qty, min_s, min_n
    ask = decimal(ask_ref)
    if not 0 < ask < 1:
        raise ValueError("invalid reference ask")
    needed = (min_n / ask / SHARE_STEP).to_integral_value(rounding=ROUND_CEILING) * SHARE_STEP
    return max(min_s, needed), min_s, min_n


def leg(rows, a, fee, latency, horizon, shares=5, min_shares=5, min_notional=5) -> ReplayResult:
    entry = later_quote(rows, a, a["sampled_at"] + latency, 10)
    if entry is None:
        return {"status": "entry_missing"}
    try:
        buy = exact_fill(
            levels(json.loads(entry["raw_book"]), "asks"),
            shares,
            fee,
            decimal(a["ask"]) + D(".01"),
        )
    except ValueError:
        return {"status": "entry_rejected"}
    if decimal(buy["shares"]) < decimal(min_shares):
        return {"status": "entry_below_min_shares"}
    if decimal(buy["notional"]) < decimal(min_notional):
        return {"status": "entry_below_min_notional"}
    result: ReplayResult = {
        "cost": float(buy["cash"]),
        "shares": float(buy["shares"]),
        "entered": entry["sampled_at"],
        "entry_source_at": entry["source_at"],
    }
    exit_row = later_quote(rows, entry, entry["sampled_at"] + horizon, 15)
    if exit_row is None:
        return {**result, "status": "exit_missing"}
    try:
        sell = exact_fill(levels(json.loads(exit_row["raw_book"]), "bids"), shares, fee, D(0), False)
    except ValueError:
        return {**result, "status": "exit_rejected"}
    return {
        **result,
        "status": "closed",
        "pnl": float(D(sell["cash"]) - D(buy["cash"])),
        "exited": exit_row["sampled_at"],
        "exit_source_at": exit_row["source_at"],
    }


def compare(
    rows,
    pairs,
    signals,
    fee_bps=100,
    latency=5,
    horizon=15,
    *,
    shares=None,
    min_shares=5,
    min_notional=5,
    fee_model=None,
):
    if not (1 <= latency <= 60 and 5 <= horizon <= 3600):
        raise ValueError("invalid assumptions")
    fee = _resolve_fee_model(fee_bps, fee_model)
    min_s = decimal(min_shares)
    min_n = decimal(min_notional)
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
        pair_skew_bad = (
            other is not None and abs(a["source_at"] - other["source_at"]) > MAX_PAIR_SKEW_SECONDS
        )
        flags = decisions(a, first, None if pair_skew_bad else other, signals)
        qty_a, _, _ = _target_shares(a["ask"], shares, min_s, min_n)
        trade = leg(quotes, a, fee, latency, horizon, qty_a, min_s, min_n)
        for name, flag in flags.items():
            result: ReplayResult
            if name == "paired_arb" and pair_skew_bad:
                result = {"status": "pair_skew_rejected"}
            elif flag is None:
                result = {"status": "missing_signal"}
            elif not flag:
                result = {"status": "abstained"}
            elif name != "paired_arb":
                result = trade
            else:
                assert other is not None
                # Size paired legs symmetrically so BOTH legs satisfy minimum-order
                # requirements regardless of outcome ordering.
                qty_b, _, _ = _target_shares(other["ask"], shares, min_s, min_n)
                pair_qty = max(qty_a, qty_b)
                first_leg = (
                    trade
                    if pair_qty == qty_a
                    else leg(quotes, a, fee, latency, horizon, pair_qty, min_s, min_n)
                )
                second = leg(
                    books[other["asset_id"]], other, fee, latency, horizon, pair_qty, min_s, min_n
                )
                if not first_leg.get("entered") or first_leg.get("entered") != second.get("entered"):
                    result = {"status": "pair_entry_unmatched"}
                elif (
                    abs(first_leg["entry_source_at"] - second["entry_source_at"])
                    > MAX_PAIR_SKEW_SECONDS
                ):
                    result = {"status": "pair_entry_skew_rejected"}
                else:
                    cost = first_leg["cost"] + second["cost"]
                    if cost >= float(pair_qty):
                        result = {"status": "no_net_edge"}
                    elif not first_leg.get("exited") or first_leg.get("exited") != second.get("exited"):
                        result = dict(status="pair_exit_unmatched", cost=cost)
                    elif (
                        abs(first_leg["exit_source_at"] - second["exit_source_at"])
                        > MAX_PAIR_SKEW_SECONDS
                    ):
                        result = dict(status="pair_exit_skew_rejected", cost=cost)
                    else:
                        result = dict(
                            status="closed",
                            cost=cost,
                            shares=float(pair_qty),
                            pnl=first_leg["pnl"] + second["pnl"],
                        )
            results[name].append(
                {**result, "event_id": event, "settled": result["status"] == "closed"}
            )
    output = {}
    baseline = {r["event_id"]: r for r in results["market"] if r["settled"]}
    for name, attempts in results.items():
        done = [r for r in attempts if r["settled"]]
        cost = sum(r["cost"] for r in done)
        pnl = sum(r["pnl"] for r in done)
        # A larger paired order may clear the notional minimum when the standalone
        # order does not. Keep its P&L but compare only observed baseline fills.
        matched = [baseline[r["event_id"]] for r in done if r["event_id"] in baseline]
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
        fee_bps=fee_bps if fee["kind"] == "flat" else None,
        fee_model=fee,
        fee_mode=fee["kind"],
        latency=latency,
        horizon=horizon,
        shares_per_leg=float(shares) if shares is not None else "auto_min_order",
        min_shares=float(min_s),
        min_notional=float(min_n),
        mode="DISPLAYED_DEPTH_REPLAY_ONLY",
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="paper.sqlite3")
    p.add_argument("--run", type=int)
    p.add_argument("--evidence")
    p.add_argument("--fee-bps", type=int, default=100)
    p.add_argument("--fee-mode", choices=["flat", "curve"], default="flat")
    p.add_argument("--fee-rate", type=str, help="curve taker fee rate (required for --fee-mode curve)")
    p.add_argument("--shares", type=float, help="fixed shares per leg; omit for minimum-order-aware sizing")
    p.add_argument("--min-shares", type=float, default=5)
    p.add_argument("--min-notional", type=float, default=5)
    p.add_argument("--latency", type=int, default=5)
    p.add_argument("--horizon", type=int, default=15)
    args = p.parse_args()
    fee_model = None
    if args.fee_mode == "curve":
        if args.fee_rate is None:
            p.error("--fee-rate is required when --fee-mode curve")
        fee_model = {"kind": "curve", "rate": args.fee_rate}
    run, rows, pairs = load(args.db, args.run)
    print(
        json.dumps(
            dict(
                run=run,
                **compare(
                    rows,
                    pairs,
                    evidence(args.evidence),
                    args.fee_bps,
                    args.latency,
                    args.horizon,
                    shares=args.shares,
                    min_shares=args.min_shares,
                    min_notional=args.min_notional,
                    fee_model=fee_model,
                ),
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
