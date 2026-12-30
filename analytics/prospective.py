"""Matched prospective comparison: midpoint, momentum, reversal, sportsbook consensus.

Zero paid API calls. Reads existing local research databases strictly read-only,
never alters strategy thresholds, and never accesses locked forecast_studies rows.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence

from analytics.clv import (
    _connect_ro,
    _has_table,
    _valid_prob,
    close_calibration_residual,
    collect_ledger_clv,
)
from analytics.registry import Registry
from analytics.stats import event_cluster_id, unbiased_score_report
from research import fingerprint

DEFAULT_EXPERIMENT_ID = "v0.18-nba-4way-prospective"
FORECASTERS = ("midpoint", "momentum", "reversal", "sportsbook_consensus")
# Match forward15.py / nba_observe.py strictly (no threshold tuning).
MOMENTUM_MIN_CHANGE = 0.02
MOMENTUM_MAX_CHANGE = 0.15
MOMENTUM_HAIRCUT = 0.01


def _clip_prob(p: float) -> float:
    return max(0.01, min(0.99, p))


def build_matched_entries(
    *,
    event_id: str,
    condition_id: str,
    asset_id: str,
    outcome: str,
    rules_hash: str,
    cutoff_at: float | None,
    observed_at: float,
    mid: float,
    change_1h: float | None,
    sportsbook_prob: float | None,
    source_tag: str,
    category: str = "sports",
    payout: float | None = None,
    verified_at: float | None = None,
    evidence: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build matched entries on identical event/outcome/rules/timestamp."""
    m = _valid_prob(mid)
    if m is None:
        return []
    cluster = event_cluster_id(
        {
            "event_id": event_id,
            "category": category,
            "cutoff_at": cutoff_at,
            "observed_at": observed_at,
        }
    )
    base = {
        "event_id": event_id,
        "condition_id": condition_id,
        "asset_id": asset_id,
        "outcome": outcome,
        "rules_hash": rules_hash,
        "cutoff_at": cutoff_at,
        "observed_at": observed_at,
        "cluster_id": cluster,
        "baseline_mid": m,
        "source_tag": source_tag,
        "payout": payout,
        "verified_at": verified_at,
        "evidence": evidence or {},
    }
    entries: list[dict[str, Any]] = [{**base, "forecaster": "midpoint", "probability": m}]
    if change_1h is not None and not isinstance(change_1h, bool) and math.isfinite(change_1h):
        mag = abs(change_1h)
        if MOMENTUM_MIN_CHANGE < mag <= MOMENTUM_MAX_CHANGE:
            sign = 1.0 if change_1h > 0 else -1.0
            uplift = 0.5 * mag - MOMENTUM_HAIRCUT
            entries.append(
                {**base, "forecaster": "momentum", "probability": _clip_prob(m + sign * uplift)}
            )
            entries.append(
                {**base, "forecaster": "reversal", "probability": _clip_prob(m - sign * uplift)}
            )
    ext = _valid_prob(sportsbook_prob)
    if ext is not None:
        entries.append({**base, "forecaster": "sportsbook_consensus", "probability": ext})
    return entries


def _record_or_resolve(
    registry: Registry,
    experiment_id: str,
    batch: Sequence[dict[str, Any]],
) -> tuple[int, int]:
    """Insert new forecast entries and resolve previously unsettled entries on re-ingest."""
    added = registry.record_forecasts(experiment_id, batch)
    resolved = 0
    if batch:
        sample = batch[0]
        raw_y = sample.get("payout")
        verified = sample.get("verified_at")
        if raw_y is not None and verified is not None:
            resolved = registry.resolve_event(
                experiment_id,
                str(sample["event_id"]),
                str(sample["condition_id"]),
                str(sample["asset_id"]),
                float(raw_y),
                float(verified),
                rules_hash=str(sample["rules_hash"]),
                source_tag=str(sample["source_tag"]),
                observed_at=float(sample["observed_at"]),
            )
    return added, resolved


def ingest_local_snapshots(
    registry: Registry,
    experiment_id: str,
    research_root: Path | str,
    *,
    paper_root: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Ingest matched forecasts & fee-adjusted CLV from existing local DBs (ZERO API calls)."""
    root = Path(research_root).expanduser().resolve()
    ts_now = time.time() if now is None else float(now)
    added_forecasts = 0
    resolved_entries = 0
    added_clv = 0
    sources_read: list[str] = []
    cached_odds_snapshots = 0

    feed_path = root / "nba-feed-v1.sqlite3"
    if feed_path.is_file():
        with closing(_connect_ro(feed_path)) as db:
            if _has_table(db, "calls"):
                cached_odds_snapshots = int(
                    db.execute("SELECT count(*) FROM calls WHERE games IS NOT NULL").fetchone()[0]
                )
        sources_read.append("nba-feed-v1.sqlite3")

    obs_path = root / "nba-observations-v1.sqlite3"
    if obs_path.is_file():
        sources_read.append("nba-observations-v1.sqlite3")
        with closing(_connect_ro(obs_path)) as db:
            if _has_table(db, "predictions"):
                for r in db.execute("SELECT * FROM predictions ORDER BY frozen, event"):
                    ext = _valid_prob(r["external"])
                    mom = _valid_prob(r["momentum"])
                    rev = _valid_prob(r["reversal"])
                    mid = _valid_prob(r["mid"])
                    if mid is None:
                        continue
                    cluster = event_cluster_id(
                        {
                            "event_id": r["event"],
                            "category": "sports",
                            "cutoff_at": r["start"],
                            "observed_at": r["frozen"],
                        }
                    )
                    base = {
                        "event_id": r["event"],
                        "condition_id": r["condition"],
                        "asset_id": r["asset"],
                        "outcome": r["outcome"],
                        "rules_hash": r["rules"],
                        "cutoff_at": r["start"],
                        "observed_at": r["frozen"],
                        "cluster_id": cluster,
                        "baseline_mid": mid,
                        "source_tag": "nba-observations-v1",
                        "payout": r["payout"],
                        "verified_at": r["verified"],
                        "evidence": {"origin": "nba-observations-v1.predictions"},
                    }
                    batch = [{**base, "forecaster": "midpoint", "probability": mid}]
                    if mom is not None:
                        batch.append({**base, "forecaster": "momentum", "probability": mom})
                    if rev is not None:
                        batch.append({**base, "forecaster": "reversal", "probability": rev})
                    if ext is not None:
                        batch.append({**base, "forecaster": "sportsbook_consensus", "probability": ext})
                    a, res = _record_or_resolve(registry, experiment_id, batch)
                    added_forecasts += a
                    resolved_entries += res

    v15_path = root / "sports-shadow-v015.sqlite3"
    if v15_path.is_file():
        sources_read.append("sports-shadow-v015.sqlite3")
        with closing(_connect_ro(v15_path)) as db:
            if _has_table(db, "predictions"):
                for r in db.execute("SELECT * FROM predictions ORDER BY frozen, event"):
                    mid = _valid_prob(r["mid"])
                    if mid is None:
                        continue
                    cluster = event_cluster_id(
                        {
                            "event_id": r["event"],
                            "category": "sports",
                            "cutoff_at": r["start"],
                            "observed_at": r["frozen"],
                        }
                    )
                    base = {
                        "event_id": r["event"],
                        "condition_id": r["condition"],
                        "asset_id": r["asset"],
                        "outcome": r["outcome"],
                        "rules_hash": r["rules"],
                        "cutoff_at": r["start"],
                        "observed_at": r["frozen"],
                        "cluster_id": cluster,
                        "baseline_mid": mid,
                        "source_tag": "sports-shadow-v015",
                        "payout": r["payout"],
                        "verified_at": r["verified"],
                        "evidence": {"origin": "sports-shadow-v015.predictions"},
                    }
                    batch = [{**base, "forecaster": "midpoint", "probability": mid}]
                    for col, name in (
                        ("momentum", "momentum"),
                        ("reversal", "reversal"),
                        ("external", "sportsbook_consensus"),
                    ):
                        val = _valid_prob(r[col])
                        if val is not None:
                            batch.append({**base, "forecaster": name, "probability": val})
                    a, res = _record_or_resolve(registry, experiment_id, batch)
                    added_forecasts += a
                    resolved_entries += res

    v16_path = root / "nba16.sqlite3"
    if v16_path.is_file():
        sources_read.append("nba16.sqlite3")
        with closing(_connect_ro(v16_path)) as db:
            if _has_table(db, "predictions"):
                for r in db.execute("SELECT * FROM predictions ORDER BY frozen, event"):
                    mid = _valid_prob(r["mid"])
                    if mid is None:
                        continue
                    ev = json.loads(r["evidence"] or "{}")
                    rules_hash = str(ev.get("rules") or "")
                    cluster = event_cluster_id(
                        {
                            "event_id": r["event"],
                            "category": "sports",
                            "cutoff_at": r["start"],
                            "observed_at": r["frozen"],
                        }
                    )
                    base = {
                        "event_id": r["event"],
                        "condition_id": r["condition"],
                        "asset_id": r["asset"],
                        "outcome": r["outcome"],
                        "rules_hash": rules_hash,
                        "cutoff_at": r["start"],
                        "observed_at": r["frozen"],
                        "cluster_id": cluster,
                        "baseline_mid": mid,
                        "source_tag": "nba16",
                        "payout": r["payout"],
                        "verified_at": r["verified"],
                        "evidence": {"origin": "nba16.predictions"},
                    }
                    batch = [{**base, "forecaster": "midpoint", "probability": mid}]
                    for col, name in (("reversal", "reversal"), ("external", "sportsbook_consensus")):
                        val = _valid_prob(r[col])
                        if val is not None:
                            batch.append({**base, "forecaster": name, "probability": val})
                    a, res = _record_or_resolve(registry, experiment_id, batch)
                    added_forecasts += a
                    resolved_entries += res

    # Fee-adjusted CLV from paper/lab ledgers (NEVER reads locked shadow_forecasts).
    if paper_root is not None:
        pr = Path(paper_root).expanduser().resolve()
        candidates = [
            ("paper", pr / "paper.sqlite3"),
            ("lab_moderate", pr / "lab" / "lab-moderate.sqlite3"),
            ("lab_experimental", pr / "lab" / "lab-experimental.sqlite3"),
            ("lab_control", pr / "lab" / "lab-control.sqlite3"),
        ]
        for label, lp in candidates:
            if not lp.is_file():
                continue
            sources_read.append(label)
            clv_rows = collect_ledger_clv(
                lp,
                source_db_label=label,
                nba_obs_path=obs_path if obs_path.is_file() else None,
                nba_feed_path=feed_path if feed_path.is_file() else None,
                now=ts_now,
            )
            added_clv += registry.record_clv(clv_rows, experiment_id=experiment_id)

    return {
        "mode": "PAPER_RESEARCH_ONLY",
        "paid_api_calls": 0,
        "experiment_id": experiment_id,
        "sources_read": sources_read,
        "cached_odds_snapshots": cached_odds_snapshots,
        "forecasts_added": added_forecasts,
        "entries_resolved": resolved_entries,
        "clv_added": added_clv,
    }


def _clv_group_summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    clv_net = [float(r["clv_pts_net"]) for r in rows if r["clv_pts_net"] is not None]
    clv_logit = [float(r["clv_logit"]) for r in rows if r["clv_logit"] is not None]
    clv_ev = [float(r["clv_ev"]) for r in rows if r["clv_ev"] is not None]
    return {
        "n_observations": len(rows),
        "mean_clv_pts_net": sum(clv_net) / len(clv_net) if clv_net else None,
        "mean_clv_logit": sum(clv_logit) / len(clv_logit) if clv_logit else None,
        "mean_clv_ev": sum(clv_ev) / len(clv_ev) if clv_ev else None,
    }


def evaluate_experiment(
    registry: Registry,
    experiment_id: str,
    *,
    draws: int = 2000,
    seed: int = 20261230,
    record_trial: bool = False,
) -> dict[str, Any]:
    """Evaluate strictly matched cohorts without cross-source splicing."""
    exp_row = registry.db.execute(
        "SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)
    ).fetchone()
    if exp_row is None:
        raise ValueError(f"unknown experiment: {experiment_id}")
    spec = json.loads(exp_row["spec_json"])
    if fingerprint(spec) != exp_row["spec_hash"]:
        raise ValueError("experiment specification integrity failure")
    min_events = int(exp_row["min_events"])
    target_diff = float(exp_row["target_brier_diff"])
    registered = set(json.loads(exp_row["forecasters_json"]))
    entries = registry.fetch_entries(experiment_id)
    by_event: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for e in entries:
        by_event[e["event_id"]][e["forecaster"]] = e

    cohorts: dict[str, tuple[str, ...]] = {}
    internal_members = tuple(m for m in ("midpoint", "momentum", "reversal") if m in registered)
    if len(internal_members) >= 2:
        cohorts["internal_matched"] = internal_members
    external_members = tuple(m for m in FORECASTERS if m in registered)
    if "sportsbook_consensus" in external_members and len(external_members) >= 2:
        cohorts["external_matched"] = external_members

    cohort_reports: dict[str, Any] = {}
    for cohort_name, members in cohorts.items():
        matched_events = [
            ev_map for ev_map in by_event.values() if all(m in ev_map for m in members)
        ]
        # Strictly prevent cross-source splicing: all matched forecasters for an event
        # must share identical identity, rules, timestamp, midpoint, source, and payout.
        clean_events = [
            ev_map
            for ev_map in matched_events
            if len(
                {
                    (
                        ev_map[m]["condition_id"],
                        ev_map[m]["asset_id"],
                        ev_map[m]["outcome"],
                        ev_map[m]["rules_hash"],
                        ev_map[m]["observed_at"],
                        ev_map[m]["baseline_mid"],
                        ev_map[m]["source_tag"],
                        ev_map[m]["payout"],
                    )
                    for m in members
                }
            )
            == 1
        ]
        spliced_excluded = len(matched_events) - len(clean_events)
        forecaster_scores: dict[str, Any] = {}
        for name in members:
            rows = [
                {
                    "event_id": ev_map[name]["event_id"],
                    "cluster_id": ev_map[name]["cluster_id"],
                    "observed_at": ev_map[name]["observed_at"],
                    "probability": ev_map[name]["probability"],
                    "baseline": ev_map[name]["baseline_mid"],
                    "payout": ev_map[name]["payout"],
                }
                for ev_map in clean_events
            ]
            score = unbiased_score_report(
                rows,
                draws=draws,
                seed=seed,
                target_brier_diff=target_diff,
                min_events=min_events,
            )
            forecaster_scores[name] = score
            if record_trial and not registry.read_only and name != "midpoint":
                registry.record_trial(
                    experiment_id=experiment_id,
                    forecaster=name,
                    cohort=cohort_name,
                    metric="paired_brier_diff",
                    estimate=score["paired_brier_diff"],
                    ci=score["paired_brier_ci95"],
                    n_events=score["n_binary_events"],
                    n_clusters=score["design_effect"]["n_clusters"],
                    mde=score["power"]["mde"],
                )
        cohort_reports[cohort_name] = {
            "matched_enrolled_events": len(clean_events),
            "spliced_excluded": spliced_excluded,
            "forecasters": forecaster_scores,
        }

    clv_rows = [
        dict(r)
        for r in registry.db.execute(
            "SELECT * FROM clv_observations WHERE experiment_id=?", (experiment_id,)
        ).fetchall()
    ]
    clv_by_group: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in clv_rows:
        details = json.loads(r.get("details_json") or "{}")
        key = f"{r['source_db']}|{details.get('strategy') or 'unknown'}|{r['close_quality']}"
        clv_by_group[key].append(r)
    return {
        "mode": "PAPER_RESEARCH_ONLY",
        "paid_api_calls": 0,
        "experiment_id": experiment_id,
        "enrolled_events": len(by_event),
        "min_events": min_events,
        "target_brier_diff": target_diff,
        "cohorts": cohort_reports,
        "clv": {
            "n_observations": len(clv_rows),
            "by_source_strategy_quality": {
                k: _clv_group_summary(vs) for k, vs in sorted(clv_by_group.items())
            },
            "close_calibration": close_calibration_residual(clv_rows, draws=draws, seed=seed),
        },
        "deferred_methods": [
            "CPCV / PBO",
            "Deflated Sharpe Ratio",
            "Hansen SPA / Newey-West Diebold-Mariano",
            "Sequential e-processes",
        ],
    }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("register", "ingest", "evaluate", "status"):
        sp = sub.add_parser(name)
        sp.add_argument("--registry", default="research-registry.sqlite3")
        if name != "status":
            sp.add_argument("--experiment-id", default=DEFAULT_EXPERIMENT_ID)
        if name == "register":
            sp.add_argument(
                "--description", default="Matched 4-way prospective comparison vs midpoint baseline"
            )
            sp.add_argument("--min-events", type=int, default=100)
            sp.add_argument("--target-brier-diff", type=float, default=0.02)
        if name == "ingest":
            sp.add_argument("--research-root", default=str(Path("~/TrackerResearch").expanduser()))
            sp.add_argument(
                "--paper-root", help="optional directory containing paper.sqlite3 and lab/"
            )
        if name == "evaluate":
            sp.add_argument("--record-trial", action="store_true")
    args = p.parse_args(argv)
    ro = args.action in ("status", "evaluate") and not getattr(args, "record_trial", False)
    with Registry(args.registry, read_only=ro) as reg:
        if args.action == "register":
            out = reg.register_experiment(
                args.experiment_id,
                args.description,
                FORECASTERS,
                min_events=args.min_events,
                target_brier_diff=args.target_brier_diff,
            )
        elif args.action == "ingest":
            out = ingest_local_snapshots(
                reg, args.experiment_id, args.research_root, paper_root=args.paper_root
            )
        elif args.action == "evaluate":
            out = evaluate_experiment(reg, args.experiment_id, record_trial=args.record_trial)
        else:
            out = reg.summary()
    print(json.dumps(out, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
