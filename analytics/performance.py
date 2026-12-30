"""Read-only metrics. Never access locked shadow forecasts."""

import json
import time
from collections import Counter, defaultdict
from statistics import mean
from analytics.validation import holm, paired_sign, walk_forward
from strategy_audit import _bootstrap_event_roi, _category
from validation import metrics


def average(values):
    return mean(values) if values else None


def summary(name, rows, draws):
    filled = [r for r in rows if r["fill"]]
    done = [r for r in filled if r["settled"]]
    changes: defaultdict[float, float] = defaultdict(float)
    for r in done:
        changes[r["settled_at"]] += r["pnl"]
    peak = equity = drawdown = 0.0
    for _, pnl in sorted(changes.items()):
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    forecasts: dict[str, dict] = {}
    for r in filled:
        if r["event_id"] and r["probability"] is not None and r["baseline"] is not None:
            forecasts.setdefault(r["event_id"], r)
    binary = [r for r in forecasts.values() if r["payout"] in (0, 1)]
    bins = defaultdict(list)
    for r in binary:
        bins[min(9, int(10 * r["probability"]))].append(r)
    cost = sum(r["cost"] for r in done)
    closed = [r["clv"] for r in filled if r["clv"] is not None]
    breakdown = {}
    for category in sorted({r["category"] for r in rows}):
        subset = [r for r in done if r["category"] == category]
        total = sum(r["cost"] for r in subset)
        net = sum(r["pnl"] for r in subset)
        breakdown[category] = dict(
            settled=len(subset), pnl=net if subset else None, roi=net / total if total else None
        )
    return dict(
        strategy=name,
        category_results=breakdown,
        attempts=len(rows),
        fills=len(filled),
        fill_rate=len(filled) / len(rows),
        rejected=sum(r["status"] == "rejected" for r in rows),
        statuses=dict(Counter(r["status"] for r in rows)),
        settled=len(done),
        events=len({r["event_id"] for r in done if r["event_id"]}),
        pnl=equity if done else None,
        roi=equity / cost if cost else None,
        drawdown=drawdown if done else None,
        exposure=sum(r["cost"] for r in filled if not r["settled"]),
        fees=sum(float(r["fill"]["fees"]) for r in filled if r["fill"].get("fees") is not None),
        slippage=average(
            [
                float(r["fill"]["slippage_vs_signal_points"])
                for r in filled
                if r["fill"].get("slippage_vs_signal_points") is not None
            ]
        ),
        closing_points=average(closed),
        missing_close=len(filled) - len(closed),
        roi_ci=_bootstrap_event_roi(done, draws=draws)["ci95"],
        scores=metrics(binary),
        p=paired_sign(binary),
        holm_p=None,
        folds=walk_forward(list(forecasts.values())),
        calibration=[
            dict(
                band=k,
                n=len(v),
                forecast=mean(x["probability"] for x in v),
                actual=mean(x["payout"] for x in v),
            )
            for k, v in sorted(bins.items())
        ],
        categories=dict(Counter(r["category"] for r in rows)),
    )


def read(db, source, filters, now, draws):
    groups = defaultdict(list)
    since = now - filters["days"] * 86400 if filters["days"] else 0
    for raw in db.execute(
        """SELECT s.*,o.mid closing FROM signals s LEFT JOIN observations o
         ON o.signal_id=s.id AND o.horizon='pre_event'
         WHERE s.legacy=0 AND s.decision='TRADE_CANDIDATE' AND s.observed_at>=?
         ORDER BY s.observed_at,s.id""",
        (since,),
    ):
        r = dict(raw)
        pick = json.loads(r["payload"]).get("pick") or {}
        category = _category(pick)
        name = source + " / " + r["model_version"]
        if filters["strategy"] and filters["strategy"] != name:
            continue
        if filters["category"] and filters["category"] != category:
            continue
        if filters["liquidity"] and float(pick.get("liquidity") or 0) < filters["liquidity"]:
            continue
        if r["baseline"] is None:
            if filters["low"] or filters["high"] < 1:
                continue
        elif not filters["low"] <= r["baseline"] <= filters["high"]:
            continue
        f = json.loads(r["fill"] or "{}")
        settled = r["status"] == "settled" and r["payout"] is not None
        cost = float(f.get("total_cost", 0))
        y = float(r["payout"]) if settled else None
        clv = (
            (float(r["closing"]) - float(f["average_price"])) * 100
            if r["closing"] is not None and f.get("average_price")
            else None
        )
        r.update(
            fill=f,
            settled=settled,
            cost=cost,
            payout=y,
            category=category,
            clv=clv,
            pnl=float(f["shares"]) * y - cost if y is not None else None,
        )
        del r["payload"], r["settlement"]
        groups[name].append(r)
    latest = db.execute("SELECT MAX(completed_at) FROM scan_runs").fetchone()[0]
    return dict(last_scan=latest, strategies=[summary(k, v, draws) for k, v in groups.items()])


def report(paths, query, reader, draws=1000, stale=900):
    now = time.time()
    f = {
        key: float(query.get(key, default))
        for key, default in dict(days=0, liquidity=0, low=0, high=1).items()
    }
    if not (
        0 <= f["days"] <= 36500 and 0 <= f["liquidity"] <= 1e15 and 0 <= f["low"] <= f["high"] <= 1
    ):
        raise ValueError("invalid range")
    f.update(strategy=query.get("strategy", ""), category=query.get("category", ""))
    items = []
    alerts = []
    for source, path in paths.items():
        if source != "paper" and not source.startswith("lab_"):
            continue
        data = reader(path, lambda db: read(db, source, f, now, draws))
        if data["status"] != "available":
            alerts.append(source + " " + data["status"])
            continue
        age = now - data["last_scan"] if data["last_scan"] else None
        if age is None or age > stale or age < 0:
            alerts.append(source + " stale or missing scan")
        for r in data["strategies"]:
            r["age_seconds"] = age
            items.append(r)
    holm(items)
    return dict(generated=now, strategies=items, alerts=alerts, filters=f)
