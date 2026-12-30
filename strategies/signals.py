"""First-outcome entry rules fixed before execution. None denotes missing evidence."""

from hashlib import sha256


def decisions(a, previous, other, evidence):
    mid = (a["bid"] + a["ask"]) / 2
    delta = mid - (previous["bid"] + previous["ask"]) / 2
    result = {
        "market": True,
        "random": sha256(a["event_id"].encode()).digest()[0] < 128,
        "momentum": delta >= 0.01,
        "reversal": delta <= -0.01,
        "imbalance": a["imbalance"] >= 0.60,
        "paired_arb": None if other is None else a["ask"] + other["ask"] < 1,
    }
    for key, threshold in (
        ("whale_usd", 5000),
        ("ranked_wallet_usd", 0),
        ("sports_probability", a["ask"] + 0.02),
    ):
        latest = max(
            (
                r
                for r in evidence
                if r["asset_id"] == a["asset_id"]
                and r["condition_id"] == a["condition_id"]
                and key in r
                and a["sampled_at"] - 120 <= r["source_at"] <= r["received_at"] <= a["sampled_at"]
            ),
            key=lambda r: r["received_at"],
            default=None,
        )
        result[key] = None if latest is None else latest[key] >= threshold and latest[key] > 0
    return result
