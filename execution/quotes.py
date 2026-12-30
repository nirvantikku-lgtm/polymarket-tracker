"""Paper quote timing. Never substitute local receipt time for exchange time."""
import time
from decimal import Decimal

from research import epoch, validate_book


def execution_quote(api, row, market, latency, trace, clock=time.time, sleep=time.sleep):
    """Retry only pre-target source timestamps, before evaluating execution economics."""
    delay = float(market.get("secondsDelay") or 0)
    if not 0 <= delay <= 60 or not 0 <= latency <= 60:
        raise ValueError("unsupported market delay")
    target = row["observed_at"] + max(delay, latency)
    previous = None
    for wait in (0, 1, 2):
        if wait:
            if clock() + wait > target + 5:
                break
            sleep(wait)
        requested = clock()
        if wait and requested > target + 5:
            break
        book = api.book(row["asset_id"])
        received = clock()
        source = epoch(book.get("timestamp"))
        depth = (book.get("bids"), book.get("asks"))
        trace.append(dict(target=target, requested=requested, received=received, source=source,
                          same_depth=None if previous is None else previous == depth))
        if wait and received > target + 5:
            raise ValueError("quote retry window expired")
        # The ledger remains authoritative for identity, spread, cash and risk checks.
        if source is None or source >= target or received < target:
            return book, received
        bids, asks = validate_book(book, row["asset_id"], row["condition_id"], received)
        if asks[0][0] - bids[0][0] > Decimal(".03"):
            return book, received
        previous = depth
    return book, received
