"""Chronological evaluation with one observation per underlying event."""

import math
from validation import metrics, MIN_TRAIN, MIN_TEST


def walk_forward(rows):
    ordered = sorted(rows, key=lambda r: (r["observed_at"], r["event_id"]))
    folds = []
    for i in range(MIN_TRAIN, len(ordered), MIN_TEST):
        boundary = ordered[i]["observed_at"]
        train = [
            r
            for r in ordered[:i]
            if r["payout"] in (0, 1)
            and r.get("settled_at") is not None
            and r["settled_at"] < boundary
            and r["observed_at"] < boundary
        ]
        test = [r for r in ordered[i : i + MIN_TEST] if r["payout"] in (0, 1)]
        if len(train) < MIN_TRAIN or len(test) < MIN_TEST:
            continue
        alpha = min((0, 0.25, 0.5, 0.75, 1), key=lambda a: metrics(train, a)["brier"])
        folds.append(dict(at=boundary, training=len(train), alpha=alpha, **metrics(test, alpha)))
    return folds


def paired_sign(rows):
    """Two-sided exact sign test for event-level squared-error differences."""
    gaps = [
        (r["probability"] - r["payout"]) ** 2 - (r["baseline"] - r["payout"]) ** 2 for r in rows
    ]
    wins = sum(g < 0 for g in gaps)
    losses = sum(g > 0 for g in gaps)
    n = wins + losses
    if n < MIN_TEST:
        return None
    k = min(wins, losses)
    # Binomial tail by recurrence, stable even with thousands of events.
    term = math.exp(
        math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1) - n * math.log(2)
    )
    total = term
    for i in range(k, 0, -1):
        term *= i / (n - i + 1)
        total += term
    return min(1, 2 * total)


def holm(items):
    tests = sorted((r["p"], i) for i, r in enumerate(items) if r.get("p") is not None)
    adjusted = 0.0
    for rank, (p, i) in enumerate(tests):
        adjusted = max(adjusted, min(1, p * (len(tests) - rank)))
        items[i]["holm_p"] = adjusted
