"""Rebuild realized account equity and outstanding cost inside the fill transaction."""

import json
from collections import defaultdict
from decimal import Decimal as D
from research import decimal, epoch, iso
from risk_guard import evaluate_risk


def _limit_warnings(limits, initial):
    warnings = []
    if limits.max_data_age_seconds < 180:
        warnings.append(
            f"risk max_data_age_seconds={limits.max_data_age_seconds} is stricter than 180s signal metadata gate"
        )
    for field in ("max_daily_loss_abs", "max_drawdown_abs", "max_portfolio_exposure"):
        raw = getattr(limits, field)
        if raw is not None and decimal(raw) > initial:
            warnings.append(f"{field}={raw} exceeds initial_equity={initial}")
    return warnings


def check(db, initial, row, market, book, cost, now, limits, switch):
    settled_rows = []
    exposure: defaultdict[str, D] = defaultdict(D)
    positions = []
    for r in db.execute(
        "SELECT id,condition_id,fill,payout,settled_at FROM signals WHERE fill IS NOT NULL"
    ):
        f = json.loads(r["fill"])
        paid = decimal(f["total_cost"])
        if r["payout"] is None:
            exposure[r["condition_id"]] += paid
            positions.append(r["id"])
        else:
            delta = decimal(f["shares"]) * decimal(r["payout"]) - paid
            settled_rows.append((r["settled_at"], r["id"], delta))
    equity = peak = initial
    daily = D(0)
    streak = 0
    last = None
    now_day = int(now // 86400)
    # Process individual fills deterministically so simultaneous settlements
    # do not collapse multiple losses into one streak step or mask drawdown.
    for ts, _, delta in sorted(settled_rows, key=lambda item: (item[0], item[1])):
        equity += delta
        peak = max(peak, equity)
        if int(ts // 86400) == now_day:
            daily += delta
        if delta < 0:
            streak += 1
            last = iso(ts)
        elif delta > 0:
            streak = 0
    updated = epoch(market.get("updatedAt"))
    realized_dd = max(D(0), peak - equity)
    state = dict(
        daily_realized_pnl=daily,
        realized_pnl=equity - initial,
        peak_equity=peak,
        current_equity=equity,
        initial_equity=initial,
        open_positions=positions,
        market_exposure=dict(exposure),
        portfolio_exposure=sum(exposure.values(), D(0)),
        consecutive_losses=streak,
        last_loss_timestamp=last,
        latest_market_timestamp=iso(updated) if updated else None,
        latest_book_timestamp=iso(epoch(book["timestamp"])),
    )
    proposal = dict(market_id=row["condition_id"], notional=cost)
    result = evaluate_risk(state, proposal, iso(now), limits, kill_switch_file=switch)
    diagnostics = dict(
        drawdown_basis="realized_only",
        realized_drawdown=str(realized_dd),
        marked_drawdown=None,
        warnings=_limit_warnings(limits, initial),
    )
    db.execute(
        "INSERT INTO fill_checks VALUES(?,?,?,?)",
        (
            row["id"],
            now,
            result["decision"],
            json.dumps(
                dict(state=state, proposal=proposal, result=result, diagnostics=diagnostics),
                default=str,
            ),
        ),
    )
    if result["decision"] != "ALLOW":
        raise ValueError("risk guard: " + result["reason"])
