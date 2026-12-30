"""Rebuild realized account equity and outstanding cost inside the fill transaction."""

import json
from collections import defaultdict
from decimal import Decimal as D
from research import iso, epoch
from risk_guard import evaluate_risk


def check(db, initial, row, market, book, cost, now, limits, switch):
    changes: defaultdict[float, D] = defaultdict(D)
    exposure: defaultdict[str, D] = defaultdict(D)
    positions = []
    for r in db.execute(
        "SELECT id,condition_id,fill,payout,settled_at FROM signals WHERE fill IS NOT NULL"
    ):
        f = json.loads(r["fill"])
        paid = D(f["total_cost"])
        if r["payout"] is None:
            exposure[r["condition_id"]] += paid
            positions.append(r["id"])
        else:
            changes[r["settled_at"]] += D(f["shares"]) * D(r["payout"]) - paid
    equity = peak = initial
    daily = D(0)
    streak = 0
    last = None
    for ts, delta in sorted(changes.items()):
        equity += delta
        peak = max(peak, equity)
        if ts // 86400 == now // 86400:
            daily += delta
        if delta < 0:
            streak += 1
            last = iso(ts)
        else:
            streak = 0
    updated = epoch(market.get("updatedAt"))
    state = dict(
        daily_realized_pnl=daily,
        realized_pnl=equity - initial,
        peak_equity=peak,
        current_equity=equity,
        initial_equity=initial,
        open_positions=positions,
        market_exposure=dict(exposure),
        portfolio_exposure=sum(exposure.values()),
        consecutive_losses=streak,
        last_loss_timestamp=last,
        latest_market_timestamp=iso(updated) if updated else None,
        latest_book_timestamp=iso(epoch(book["timestamp"])),
    )
    proposal = dict(market_id=row["condition_id"], notional=cost)
    result = evaluate_risk(state, proposal, iso(now), limits, kill_switch_file=switch)
    db.execute(
        "INSERT INTO fill_checks VALUES(?,?,?,?)",
        (
            row["id"],
            now,
            result["decision"],
            json.dumps(dict(state=state, proposal=proposal, result=result), default=str),
        ),
    )
    if result["decision"] != "ALLOW":
        raise ValueError("risk guard: " + result["reason"])
