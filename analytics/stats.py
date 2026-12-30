"""Unbiased proper scoring, Murphy decomposition, cluster CIs and MDE (stdlib-only)."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from datetime import datetime, timezone
from statistics import NormalDist, mean
from typing import Any, Callable, Sequence

from validation import LOG_LOSS_EPS, _clip

DEFAULT_BOOTSTRAP_DRAWS = 2000
DEFAULT_SEED = 20261230
_NORM = NormalDist()


def _valid_prob(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(x) or not (0.0 < x < 1.0):
        return None
    return x


def logit(p: float) -> float:
    if isinstance(p, bool) or not math.isfinite(p):
        raise ValueError("logit requires finite probability")
    q = _clip(p)
    return math.log(q / (1.0 - q))


def log_loss_value(p: float, y: float) -> tuple[float, bool]:
    if isinstance(p, bool) or isinstance(y, bool) or not (math.isfinite(p) and math.isfinite(y)):
        raise ValueError("log_loss_value requires finite inputs")
    clipped = p < LOG_LOSS_EPS or p > 1.0 - LOG_LOSS_EPS
    q = _clip(p)
    return -(y * math.log(q) + (1.0 - y) * math.log(1.0 - q)), clipped


def paired_brier_diffs(rows: Sequence[dict[str, Any]]) -> list[float]:
    """(p - y)^2 - (q - y)^2; negative favors candidate probability p over baseline q."""
    out: list[float] = []
    for r in rows:
        p, q, y = float(r["probability"]), float(r["baseline"]), float(r["payout"])
        out.append((p - q) * (p + q - 2.0 * y))
    return out


def event_cluster_id(row: dict[str, Any]) -> str:
    """Deterministic fallback cluster identity to avoid overstating independence."""
    if row.get("cluster_id"):
        return str(row["cluster_id"])
    if row.get("series_slug"):
        return "series:" + str(row["series_slug"])
    cat = row.get("category")
    ts = row.get("cutoff_at") if row.get("cutoff_at") is not None else row.get("observed_at")
    if cat and ts is not None and not isinstance(ts, bool):
        try:
            ft = float(ts)
            if math.isfinite(ft):
                day = datetime.fromtimestamp(ft, timezone.utc).strftime("%Y-%m-%d")
                return f"{cat}:{day}"
        except (TypeError, ValueError, OverflowError):
            pass
    return "event:" + str(row.get("event_id", ""))


def murphy_decomposition(
    pairs: Sequence[tuple[float, float]],
    *,
    n_bins: int = 5,
    quantile: bool = True,
) -> dict[str, Any]:
    """Exact Murphy (1973) / Brocker (2009) Brier decomposition with within-bin residual.

    In quantile mode, tied forecast values are never split across bins so constant
    forecasts always report zero reliability and zero resolution regardless of order.
    """
    n = len(pairs)
    if n == 0:
        return {
            "n": 0,
            "brier": None,
            "reliability": None,
            "resolution": None,
            "uncertainty": None,
            "within_bin": None,
            "identity_error": None,
            "bins": 0,
        }
    brier = sum((p - y) ** 2 for p, y in pairs) / n
    ybar = sum(y for _, y in pairs) / n
    unc = ybar * (1.0 - ybar)
    k_bins = max(1, min(n_bins, n))
    buckets: dict[int, list[tuple[float, float]]] = defaultdict(list)
    if quantile:
        ordered = sorted(pairs, key=lambda item: item[0])
        # Group identical probabilities first so ties always share one bin.
        runs: list[list[tuple[float, float]]] = []
        for item in ordered:
            if not runs or item[0] != runs[-1][0][0]:
                runs.append([item])
            else:
                runs[-1].append(item)
        target_size = n / k_bins
        bin_idx = 0
        count = 0
        for run in runs:
            if count > 0 and bin_idx < k_bins - 1 and count + len(run) / 2.0 >= target_size:
                bin_idx += 1
                count = 0
            buckets[bin_idx].extend(run)
            count += len(run)
    else:
        for p, y in pairs:
            buckets[min(k_bins - 1, max(0, int(p * k_bins)))].append((p, y))
    rel = 0.0
    res = 0.0
    within = 0.0
    for items in buckets.values():
        nk = len(items)
        pk = sum(p for p, _ in items) / nk
        yk = sum(y for _, y in items) / nk
        rel += nk * (pk - yk) ** 2
        res += nk * (yk - ybar) ** 2
        for p, y in items:
            within += (p - pk) ** 2 - 2.0 * (p - pk) * (y - yk)
    rel /= n
    res /= n
    within /= n
    reconstructed = rel - res + unc + within
    return {
        "n": n,
        "brier": brier,
        "reliability": rel,
        "resolution": res,
        "uncertainty": unc,
        "within_bin": within,
        "identity_error": abs(brier - reconstructed),
        "bins": len(buckets),
    }


def cluster_design_effect(
    rows: Sequence[dict[str, Any]],
    values: Sequence[float],
    cluster_fn: Callable[[dict[str, Any]], str] = event_cluster_id,
) -> dict[str, Any]:
    """One-way ANOVA ICC and unbalanced Kish design effect DEFF = 1 + (m_kish - 1) * max(0, rho)."""
    n = len(values)
    if n != len(rows):
        raise ValueError("rows and values length mismatch")
    if n == 0:
        return {
            "n": 0,
            "n_clusters": 0,
            "mean_cluster_size": None,
            "kish_cluster_size": None,
            "icc": None,
            "deff": None,
            "n_eff": 0.0,
        }
    groups: dict[str, list[float]] = defaultdict(list)
    for row, val in zip(rows, values):
        groups[cluster_fn(row)].append(val)
    k = len(groups)
    m_bar = n / k
    m_kish = sum(len(g) ** 2 for g in groups.values()) / n
    # Single cluster with multiple observations cannot estimate between-cluster variance
    # or claim n_eff == n.
    if k < 2:
        if n == 1:
            return {
                "n": 1,
                "n_clusters": 1,
                "mean_cluster_size": 1.0,
                "kish_cluster_size": 1.0,
                "icc": None,
                "deff": None,
                "n_eff": 1.0,
            }
        return {
            "n": n,
            "n_clusters": 1,
            "mean_cluster_size": m_bar,
            "kish_cluster_size": m_kish,
            "icc": None,
            "deff": None,
            "n_eff": None,
        }
    if n <= k:
        # All singletons: no within-cluster correlation observable.
        return {
            "n": n,
            "n_clusters": k,
            "mean_cluster_size": 1.0,
            "kish_cluster_size": 1.0,
            "icc": 0.0,
            "deff": 1.0,
            "n_eff": float(n),
        }
    grand = sum(values) / n
    ss_between = sum(len(g) * (mean(g) - grand) ** 2 for g in groups.values())
    ss_within = sum((x - mean(g)) ** 2 for g in groups.values() for x in g)
    ms_between = ss_between / (k - 1)
    ms_within = ss_within / (n - k)
    m0 = (n - m_kish) / (k - 1)
    denom = ms_between + (m0 - 1.0) * ms_within
    rho = (ms_between - ms_within) / denom if denom > 0 and m0 > 0 else 0.0
    rho_clamped = max(0.0, min(1.0, rho))
    deff = 1.0 + (m_kish - 1.0) * rho_clamped
    return {
        "n": n,
        "n_clusters": k,
        "mean_cluster_size": m_bar,
        "kish_cluster_size": m_kish,
        "icc": rho,
        "deff": deff,
        "n_eff": n / deff,
    }


def cluster_bootstrap_ci(
    rows: Sequence[dict[str, Any]],
    values: Sequence[float],
    *,
    cluster_fn: Callable[[dict[str, Any]], str] = event_cluster_id,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = DEFAULT_SEED,
    min_clusters: int = 2,
) -> dict[str, Any]:
    """Deterministic cluster-level percentile bootstrap 95% CI for the mean of values."""
    if len(rows) != len(values):
        raise ValueError("rows and values length mismatch")
    if draws <= 0:
        raise ValueError("draws must be positive")
    acc: dict[str, list[float]] = defaultdict(list)
    for row, val in zip(rows, values):
        acc[cluster_fn(row)].append(float(val))
    aggregates = [(sum(vals), len(vals)) for _, vals in sorted(acc.items())]
    k = len(aggregates)
    if k < min_clusters:
        return {
            "ci95": None,
            "n_clusters": k,
            "draws": 0,
            "warning": f"requires >= {min_clusters} clusters",
        }
    rng = random.Random(seed)
    estimates: list[float] = []
    for _ in range(draws):
        chosen = rng.choices(aggregates, k=k)
        total_w = sum(item[1] for item in chosen)
        if total_w > 0:
            estimates.append(sum(item[0] for item in chosen) / total_w)
    estimates.sort()
    lo_idx = max(0, int(0.025 * len(estimates)))
    hi_idx = min(len(estimates) - 1, max(0, int(0.975 * len(estimates)) - 1))
    warning = f"low cluster count (k={k}); interval is coarse" if k < 10 else None
    return {
        "ci95": [estimates[lo_idx], estimates[hi_idx]],
        "n_clusters": k,
        "draws": len(estimates),
        "warning": warning,
    }


def minimum_detectable_effect(
    values: Sequence[float],
    *,
    n_eff: float | None = None,
    alpha: float = 0.05,
    power: float = 0.80,
    two_sided: bool = True,
    target_effect: float | None = None,
) -> dict[str, Any]:
    """Normal-approximation MDE using stdlib NormalDist (no scipy dependency).

    required_n_for_target is in *effective independent events* (multiply by DEFF for raw n).
    """
    n = len(values)
    if n < 2 or any(isinstance(v, bool) or not math.isfinite(v) for v in values):
        return {
            "mde": None,
            "sd": None,
            "n_eff": n_eff,
            "required_n_eff_for_target": None,
            "required_n_for_target": None,
        }
    eff = float(n) if n_eff is None else float(n_eff)
    if eff <= 0 or not math.isfinite(eff) or not (0.0 < alpha < 1.0) or not (0.0 < power < 1.0):
        return {
            "mde": None,
            "sd": None,
            "n_eff": n_eff,
            "required_n_eff_for_target": None,
            "required_n_for_target": None,
        }
    mu = sum(values) / n
    var = sum((x - mu) ** 2 for x in values) / (n - 1)
    sd = math.sqrt(max(0.0, var))
    z_alpha = _NORM.inv_cdf(1.0 - (alpha / 2.0 if two_sided else alpha))
    z_beta = _NORM.inv_cdf(power)
    mde = (z_alpha + z_beta) * sd / math.sqrt(eff)
    req_n = None
    if target_effect is not None and target_effect > 0 and sd > 0:
        req_n = math.ceil(((z_alpha + z_beta) * sd / target_effect) ** 2)
    return {
        "mde": mde,
        "sd": sd,
        "n_eff": eff,
        "alpha": alpha,
        "power": power,
        "two_sided": two_sided,
        "required_n_eff_for_target": req_n,
        "required_n_for_target": req_n,
    }


def unbiased_score_report(
    rows: Sequence[dict[str, Any]],
    *,
    cluster_fn: Callable[[dict[str, Any]], str] = event_cluster_id,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = DEFAULT_SEED,
    target_brier_diff: float = 0.02,
    min_events: int = 30,
) -> dict[str, Any]:
    """Score unconditional forecast rows (never filled-only) against midpoint baseline."""
    binary: list[dict[str, Any]] = []
    fractional_excluded = 0
    unresolved_excluded = 0
    invalid_excluded = 0
    for r in rows:
        p = _valid_prob(r.get("probability"))
        q = _valid_prob(r.get("baseline"))
        if p is None or q is None or not r.get("event_id"):
            invalid_excluded += 1
            continue
        raw_y = r.get("payout")
        if raw_y is None:
            unresolved_excluded += 1
            continue
        if isinstance(raw_y, bool):
            invalid_excluded += 1
            continue
        try:
            y = float(raw_y)
        except (TypeError, ValueError, OverflowError):
            invalid_excluded += 1
            continue
        if not math.isfinite(y) or not (0.0 <= y <= 1.0):
            invalid_excluded += 1
            continue
        if y not in (0.0, 1.0):
            fractional_excluded += 1
            continue
        binary.append({**r, "probability": p, "baseline": q, "payout": y})

    # Enforce at most one observation per event_id (earliest observed_at).
    dedup: dict[str, dict[str, Any]] = {}
    for item in sorted(
        binary, key=lambda x: (float(x.get("observed_at") or 0.0), str(x["event_id"]))
    ):
        dedup.setdefault(str(item["event_id"]), item)
    selected = list(dedup.values())
    n = len(selected)
    base_meta = {
        "total_rows": len(rows),
        "n_binary_events": n,
        "fractional_excluded": fractional_excluded,
        "unresolved_excluded": unresolved_excluded,
        "invalid_excluded": invalid_excluded,
        "log_loss_eps": LOG_LOSS_EPS,
    }
    if n == 0:
        return {
            **base_meta,
            "brier": None,
            "baseline_brier": None,
            "brier_skill": None,
            "log_loss": None,
            "baseline_log_loss": None,
            "log_loss_skill": None,
            "clipped_count": 0,
            "calibration_bias": None,
            "baseline_bias": None,
            "paired_brier_diff": None,
            "paired_brier_ci95": None,
            "paired_log_loss_diff": None,
            "paired_log_loss_ci95": None,
            "design_effect": cluster_design_effect([], []),
            "power": minimum_detectable_effect([]),
            "murphy_model": murphy_decomposition([]),
            "murphy_baseline": murphy_decomposition([]),
            "calibration_bands": [],
            "underpowered": True,
        }

    brier_model = sum((r["probability"] - r["payout"]) ** 2 for r in selected) / n
    brier_base = sum((r["baseline"] - r["payout"]) ** 2 for r in selected) / n
    ll_model_vals = []
    ll_base_vals = []
    clipped_count = 0
    for r in selected:
        lm, cm = log_loss_value(r["probability"], r["payout"])
        lb, cb = log_loss_value(r["baseline"], r["payout"])
        ll_model_vals.append(lm)
        ll_base_vals.append(lb)
        clipped_count += int(cm or cb)
    ll_model = sum(ll_model_vals) / n
    ll_base = sum(ll_base_vals) / n
    d_brier = paired_brier_diffs(selected)
    d_ll = [lm - lb for lm, lb in zip(ll_model_vals, ll_base_vals)]
    deff = cluster_design_effect(selected, d_brier, cluster_fn=cluster_fn)
    ci_brier = cluster_bootstrap_ci(
        selected, d_brier, cluster_fn=cluster_fn, draws=draws, seed=seed
    )
    ci_ll = cluster_bootstrap_ci(selected, d_ll, cluster_fn=cluster_fn, draws=draws, seed=seed + 1)
    n_eff = deff["n_eff"]
    power = (
        minimum_detectable_effect(d_brier, n_eff=n_eff, target_effect=target_brier_diff)
        if n_eff is not None
        else {"mde": None, "sd": None, "n_eff": None, "required_n_eff_for_target": None, "required_n_for_target": None}
    )
    bands: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in selected:
        bands[min(9, int(r["probability"] * 10))].append(r)
    mde_val = power["mde"]
    underpowered = (
        n < min_events
        or deff["n_clusters"] < 2
        or ci_brier["ci95"] is None
        or mde_val is None
        or mde_val > target_brier_diff
    )
    return {
        **base_meta,
        "brier": brier_model,
        "baseline_brier": brier_base,
        "brier_skill": (1.0 - brier_model / brier_base) if brier_base > 0 else None,
        "log_loss": ll_model,
        "baseline_log_loss": ll_base,
        "log_loss_skill": (1.0 - ll_model / ll_base) if ll_base > 0 else None,
        "clipped_count": clipped_count,
        "calibration_bias": sum(r["payout"] - r["probability"] for r in selected) / n,
        "baseline_bias": sum(r["payout"] - r["baseline"] for r in selected) / n,
        "paired_brier_diff": sum(d_brier) / n,
        "paired_brier_ci95": ci_brier["ci95"],
        "paired_brier_ci_meta": ci_brier,
        "paired_log_loss_diff": sum(d_ll) / n,
        "paired_log_loss_ci95": ci_ll["ci95"],
        "design_effect": deff,
        "power": power,
        "murphy_model": murphy_decomposition([(r["probability"], r["payout"]) for r in selected]),
        "murphy_baseline": murphy_decomposition([(r["baseline"], r["payout"]) for r in selected]),
        "calibration_bands": [
            {
                "band": f"{k * 10}-{(k + 1) * 10}%",
                "n": len(vs),
                "mean_forecast": mean(x["probability"] for x in vs),
                "observed_frequency": mean(x["payout"] for x in vs),
            }
            for k, vs in sorted(bands.items())
        ],
        "underpowered": underpowered,
    }


def load_unlocked_shadow_forecasts(
    db: Any, strategy: str | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Load shadow_forecasts while excluding any row belonging to an active locked study.

    Filtering happens inside SQL so locked study rows are never materialized in Python.
    Uses a single read snapshot when the connection is not already in a transaction.
    """
    has_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shadow_forecasts'"
    ).fetchone()
    if not has_table:
        return [], 0
    has_studies = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='forecast_studies'"
    ).fetchone()
    params: list[Any] = []
    where = []
    if strategy is not None:
        where.append("sf.strategy = ?")
        params.append(strategy)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    if not has_studies:
        rows = [
            dict(r)
            for r in db.execute(
                f"SELECT sf.* FROM shadow_forecasts sf {where_sql} ORDER BY sf.observed_at, sf.event_id",
                params,
            ).fetchall()
        ]
        return rows, 0
    locked_cond = (
        "EXISTS (SELECT 1 FROM forecast_studies fs "
        "WHERE fs.strategy = sf.strategy AND fs.final_report IS NULL "
        "AND sf.observed_at >= fs.created_at AND sf.observed_at < fs.enroll_until)"
    )
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN")
        started_tx = True
    try:
        withheld_sql = (
            f"SELECT count(*) FROM shadow_forecasts sf {where_sql} "
            f"{'AND' if where else 'WHERE'} {locked_cond}"
        )
        withheld = int(db.execute(withheld_sql, params).fetchone()[0])
        unlocked_sql = (
            f"SELECT sf.* FROM shadow_forecasts sf {where_sql} "
            f"{'AND' if where else 'WHERE'} NOT {locked_cond} "
            "ORDER BY sf.observed_at, sf.event_id"
        )
        rows = [dict(r) for r in db.execute(unlocked_sql, params).fetchall()]
        return rows, withheld
    finally:
        if started_tx:
            db.execute("ROLLBACK")
