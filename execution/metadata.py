"""Bounded Gamma refresh for the main and lab paper execution paths."""

import time

from research import audit_market, epoch, fee_assumption


def execution_market(original, lookup, alternate, max_age, trace, clock=time.time):
    """Try one independent slug lookup only for stale or regressed list metadata."""
    slug = original["slug"]
    reference = audit_market(original, clock())
    if not reference["pass"]:
        raise ValueError("invalid signal market")
    signal_stamp = epoch(original["updatedAt"])
    for route, fetch in (("list", lookup), ("slug", alternate)):
        if fetch is None:
            break
        market = fetch(slug)
        received = clock()
        if not market:
            raise ValueError("market missing at fill time")
        source = epoch(market.get("updatedAt"))
        trace.append(dict(route=route, source=source, received=received))
        if source is None or source > received:
            raise ValueError("invalid market timestamp")
        if market.get("acceptingOrders") is not True or market.get("enableOrderBook") is not True:
            raise ValueError("order acceptance not confirmed")
        audit = audit_market(market, received)
        fields = ("slug", "condition_id", "event_id", "asset_ids", "outcomes", "rules_hash")
        if (
            not audit["pass"]
            or any(audit[k] != reference[k] for k in fields)
            or market.get("id") != original.get("id")
        ):
            raise ValueError("market identity/rules changed or audit failed")
        if fee_assumption(market)[0] != fee_assumption(original)[0] or market.get(
            "feeSchedule"
        ) != original.get("feeSchedule"):
            raise ValueError("fee schedule changed")
        if market.get("secondsDelay") != original.get("secondsDelay"):
            raise ValueError("market delay changed")
        if source >= signal_stamp and received - source <= max_age:
            return market
    raise ValueError("market metadata stale or older than signal after refresh")
