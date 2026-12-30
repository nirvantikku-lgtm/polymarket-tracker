"""Bound retries during outages, bisect malformed responses, rotate failed rows."""

MALFORMED_ERRORS = (ValueError, TypeError, KeyError, ArithmeticError)


def resolve_batch(api, rows, max_calls=15):
    """Split outcomes into (good, malformed, transient, unvisited, errors).

    Unvisited rows when the call budget is exhausted are never penalized.
    Transient transport/5xx errors do not bisect into repeated failing calls.
    """
    good: list[tuple] = []
    malformed: list[dict] = []
    transient: list[dict] = []
    unvisited: list[dict] = []
    errors: list[str] = []
    calls = 0

    def visit(batch):
        nonlocal calls
        if not batch:
            return
        if calls >= max_calls:
            unvisited.extend(batch)
            return
        calls += 1
        try:
            payouts = api.final_payouts(
                [(r["asset_id"], r["condition_id"], r["outcome"]) for r in batch]
            )
        except Exception as exc:
            errors.append(type(exc).__name__)
            if isinstance(exc, MALFORMED_ERRORS):
                if len(batch) > 1:
                    mid = len(batch) // 2
                    visit(batch[:mid])
                    visit(batch[mid:])
                else:
                    malformed.extend(batch)
            else:
                transient.extend(batch)
        else:
            good.extend((r, payouts.get(r["asset_id"])) for r in batch)

    visit(rows)
    return good, malformed, transient, unvisited, errors


def resolve(api, rows):
    """Backward-compatible wrapper returning (good, bad, errors)."""
    good, malformed, transient, unvisited, errors = resolve_batch(api, rows)
    return good, malformed + transient + unvisited, errors
