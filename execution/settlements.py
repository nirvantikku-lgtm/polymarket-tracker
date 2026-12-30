"""Bound retries during outages, bisect malformed responses, rotate failed rows."""


def resolve(api, rows):
    good: list[tuple] = []
    bad: list[dict] = []
    errors: list[str] = []
    calls = 0

    def visit(batch):
        nonlocal calls
        if calls >= 15:
            bad.extend(batch)
            return
        calls += 1
        try:
            payouts = api.final_payouts(
                [(r["asset_id"], r["condition_id"], r["outcome"]) for r in batch]
            )
        except Exception as exc:
            errors.append(type(exc).__name__)
            if (
                isinstance(exc, (ValueError, TypeError, KeyError, ArithmeticError))
                and len(batch) > 1
            ):
                mid = len(batch) // 2
                visit(batch[:mid])
                visit(batch[mid:])
            else:
                bad.extend(batch)
        else:
            good.extend((r, payouts.get(r["asset_id"])) for r in batch)

    visit(rows)
    return good, bad, errors
