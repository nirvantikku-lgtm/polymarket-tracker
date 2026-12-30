"""Separate append-only experiment registry DB. Never modifies paper or lab ledgers."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote

from research import canonical, fingerprint

PROTOCOL = "v0.18-pr2-matched-prospective"

REGISTRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    protocol TEXT NOT NULL,
    description TEXT NOT NULL,
    forecasters_json TEXT NOT NULL,
    cluster_rule TEXT NOT NULL,
    min_events INTEGER NOT NULL,
    target_brier_diff REAL NOT NULL,
    status TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    spec_hash TEXT UNIQUE NOT NULL,
    final_report TEXT
);
CREATE TABLE IF NOT EXISTS forecast_entries (
    experiment_id TEXT NOT NULL REFERENCES experiments(experiment_id),
    forecaster TEXT NOT NULL,
    event_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    rules_hash TEXT NOT NULL,
    cutoff_at REAL,
    observed_at REAL NOT NULL,
    cluster_id TEXT NOT NULL,
    probability REAL NOT NULL CHECK(probability > 0 AND probability < 1),
    baseline_mid REAL NOT NULL CHECK(baseline_mid > 0 AND baseline_mid < 1),
    source_tag TEXT NOT NULL,
    payout REAL CHECK(payout IS NULL OR (payout >= 0 AND payout <= 1)),
    verified_at REAL,
    evidence_json TEXT NOT NULL,
    PRIMARY KEY(experiment_id, forecaster, event_id)
);
CREATE INDEX IF NOT EXISTS fe_exp_event ON forecast_entries(experiment_id, event_id);
CREATE TABLE IF NOT EXISTS clv_observations (
    source_db TEXT NOT NULL,
    record_key TEXT NOT NULL,
    close_source TEXT NOT NULL,
    experiment_id TEXT REFERENCES experiments(experiment_id),
    event_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    cutoff_at REAL,
    close_quality TEXT NOT NULL,
    close_source_at REAL,
    close_prob REAL NOT NULL CHECK(close_prob > 0 AND close_prob < 1),
    entry_mid REAL,
    entry_effective REAL,
    clv_pts_gross REAL,
    clv_pts_net REAL,
    clv_logit REAL,
    clv_ev REAL,
    fee_drag_pts REAL,
    external_age_to_start_seconds REAL,
    payout REAL,
    recorded_at REAL NOT NULL,
    details_json TEXT NOT NULL,
    PRIMARY KEY(source_db, record_key, close_source)
);
CREATE INDEX IF NOT EXISTS clv_obs_event ON clv_observations(event_id, close_quality);
CREATE TABLE IF NOT EXISTS experiment_trials (
    trial_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES experiments(experiment_id),
    recorded_at REAL NOT NULL,
    forecaster TEXT NOT NULL,
    cohort TEXT NOT NULL,
    metric TEXT NOT NULL,
    estimate REAL,
    ci_low REAL,
    ci_high REAL,
    n_events INTEGER NOT NULL,
    n_clusters INTEGER NOT NULL,
    mde REAL
);
CREATE TRIGGER IF NOT EXISTS experiments_no_delete
BEFORE DELETE ON experiments
BEGIN SELECT RAISE(ABORT, 'experiments cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS experiments_no_reconfigure
BEFORE UPDATE ON experiments
WHEN NEW.experiment_id != OLD.experiment_id OR NEW.created_at != OLD.created_at
 OR NEW.protocol != OLD.protocol OR NEW.spec_json != OLD.spec_json
 OR NEW.spec_hash != OLD.spec_hash OR OLD.final_report IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'experiment specification is locked'); END;
CREATE TRIGGER IF NOT EXISTS forecast_entries_no_delete
BEFORE DELETE ON forecast_entries
BEGIN SELECT RAISE(ABORT, 'forecast_entries is append-only'); END;
CREATE TRIGGER IF NOT EXISTS forecast_entries_no_reconfigure
BEFORE UPDATE ON forecast_entries
WHEN NEW.experiment_id != OLD.experiment_id OR NEW.forecaster != OLD.forecaster
 OR NEW.event_id != OLD.event_id OR NEW.condition_id != OLD.condition_id
 OR NEW.asset_id != OLD.asset_id OR NEW.outcome != OLD.outcome
 OR NEW.rules_hash != OLD.rules_hash OR NEW.observed_at != OLD.observed_at
 OR NEW.probability != OLD.probability OR NEW.baseline_mid != OLD.baseline_mid
 OR NEW.evidence_json != OLD.evidence_json
 OR (OLD.payout IS NOT NULL AND (NEW.payout IS NOT OLD.payout OR NEW.verified_at IS NOT OLD.verified_at))
BEGIN SELECT RAISE(ABORT, 'frozen forecast entry cannot be modified'); END;
CREATE TRIGGER IF NOT EXISTS clv_observations_no_delete
BEFORE DELETE ON clv_observations
BEGIN SELECT RAISE(ABORT, 'clv_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS experiment_trials_no_delete
BEFORE DELETE ON experiment_trials
BEGIN SELECT RAISE(ABORT, 'experiment_trials cannot be deleted'); END;
"""


class Registry:
    """Isolated SQLite experiment registry; never shares a file with live ledgers."""

    def __init__(self, path: Path | str, *, read_only: bool = False) -> None:
        self.path = Path(path).expanduser().resolve()
        self.read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(f"registry not found: {self.path}")
            uri = "file:" + quote(str(self.path), safe="/") + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA query_only=ON")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(REGISTRY_SCHEMA)

    def __enter__(self) -> Registry:
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def register_experiment(
        self,
        experiment_id: str,
        description: str,
        forecasters: Sequence[str],
        *,
        cluster_rule: str = "category_utc_day",
        min_events: int = 100,
        target_brier_diff: float = 0.02,
        now: float | None = None,
    ) -> dict[str, Any]:
        if self.read_only:
            raise PermissionError("registry is read-only")
        if not experiment_id or not forecasters:
            raise ValueError("experiment_id and forecasters are required")
        ts = time.time() if now is None else float(now)
        unique_forecasters = sorted(set(forecasters))
        spec = {
            "experiment_id": experiment_id,
            "protocol": PROTOCOL,
            "description": description,
            "forecasters": unique_forecasters,
            "cluster_rule": cluster_rule,
            "min_events": int(min_events),
            "target_brier_diff": float(target_brier_diff),
            "created_at": ts,
            "mode": "PAPER_RESEARCH_ONLY",
        }
        digest = fingerprint(spec)
        with self.db:
            exists = self.db.execute(
                "SELECT spec_hash FROM experiments WHERE experiment_id=?", (experiment_id,)
            ).fetchone()
            if exists is not None:
                raise ValueError(f"experiment already registered: {experiment_id}")
            self.db.execute(
                """INSERT INTO experiments
                (experiment_id,created_at,protocol,description,forecasters_json,
                 cluster_rule,min_events,target_brier_diff,status,spec_json,spec_hash,final_report)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)""",
                (
                    experiment_id,
                    ts,
                    PROTOCOL,
                    description,
                    canonical(unique_forecasters),
                    cluster_rule,
                    int(min_events),
                    float(target_brier_diff),
                    "active",
                    canonical(spec),
                    digest,
                ),
            )
        return {"status": "registered", "spec_hash": digest, "specification": spec}

    def record_forecasts(self, experiment_id: str, entries: Sequence[dict[str, Any]]) -> int:
        if self.read_only:
            raise PermissionError("registry is read-only")
        added = 0
        with self.db:
            for e in entries:
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO forecast_entries
                    (experiment_id,forecaster,event_id,condition_id,asset_id,outcome,rules_hash,
                     cutoff_at,observed_at,cluster_id,probability,baseline_mid,source_tag,
                     payout,verified_at,evidence_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        experiment_id,
                        str(e["forecaster"]),
                        str(e["event_id"]),
                        str(e["condition_id"]),
                        str(e["asset_id"]),
                        str(e["outcome"]),
                        str(e["rules_hash"]),
                        e.get("cutoff_at"),
                        float(e["observed_at"]),
                        str(e["cluster_id"]),
                        float(e["probability"]),
                        float(e["baseline_mid"]),
                        str(e["source_tag"]),
                        e.get("payout"),
                        e.get("verified_at"),
                        canonical(e.get("evidence") or {}),
                    ),
                )
                added += cur.rowcount
        return added

    def resolve_event(
        self,
        experiment_id: str,
        event_id: str,
        condition_id: str,
        asset_id: str,
        payout: float,
        verified_at: float,
    ) -> int:
        if self.read_only:
            raise PermissionError("registry is read-only")
        if not (0.0 <= payout <= 1.0):
            raise ValueError("payout must be within [0, 1]")
        with self.db:
            cur = self.db.execute(
                """UPDATE forecast_entries SET payout=?, verified_at=?
                   WHERE experiment_id=? AND event_id=? AND condition_id=? AND asset_id=?
                   AND payout IS NULL""",
                (float(payout), float(verified_at), experiment_id, event_id, condition_id, asset_id),
            )
        return cur.rowcount

    def record_clv(self, rows: Sequence[dict[str, Any]], experiment_id: str | None = None) -> int:
        if self.read_only:
            raise PermissionError("registry is read-only")
        added = 0
        with self.db:
            for r in rows:
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO clv_observations
                    (source_db,record_key,close_source,experiment_id,event_id,condition_id,
                     asset_id,outcome,cutoff_at,close_quality,close_source_at,close_prob,
                     entry_mid,entry_effective,clv_pts_gross,clv_pts_net,clv_logit,clv_ev,
                     fee_drag_pts,external_age_to_start_seconds,payout,recorded_at,details_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(r["source_db"]),
                        str(r["record_key"]),
                        str(r["close_source"]),
                        experiment_id,
                        str(r["event_id"]),
                        str(r["condition_id"]),
                        str(r["asset_id"]),
                        str(r["outcome"]),
                        r.get("cutoff_at"),
                        str(r["close_quality"]),
                        r.get("close_source_at"),
                        float(r["close_prob"]),
                        r.get("entry_mid"),
                        r.get("entry_effective"),
                        r.get("clv_pts_gross"),
                        r.get("clv_pts_net"),
                        r.get("clv_logit"),
                        r.get("clv_ev"),
                        r.get("fee_drag_pts"),
                        r.get("external_age_to_start_seconds"),
                        r.get("payout"),
                        float(r["recorded_at"]),
                        canonical(r.get("details") or {}),
                    ),
                )
                added += cur.rowcount
        return added

    def record_trial(
        self,
        experiment_id: str,
        forecaster: str,
        cohort: str,
        metric: str,
        estimate: float | None,
        ci: Sequence[float] | None,
        n_events: int,
        n_clusters: int,
        mde: float | None,
        now: float | None = None,
    ) -> str:
        if self.read_only:
            raise PermissionError("registry is read-only")
        ts = time.time() if now is None else float(now)
        tid = fingerprint(
            {
                "experiment_id": experiment_id,
                "forecaster": forecaster,
                "cohort": cohort,
                "metric": metric,
                "n_events": n_events,
                "at": ts,
            }
        )
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO experiment_trials
                (trial_id,experiment_id,recorded_at,forecaster,cohort,metric,
                 estimate,ci_low,ci_high,n_events,n_clusters,mde)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    tid,
                    experiment_id,
                    ts,
                    forecaster,
                    cohort,
                    metric,
                    estimate,
                    ci[0] if ci else None,
                    ci[1] if ci else None,
                    int(n_events),
                    int(n_clusters),
                    mde,
                ),
            )
        return tid

    def fetch_entries(self, experiment_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM forecast_entries WHERE experiment_id=? ORDER BY observed_at, event_id, forecaster",
            (experiment_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def summary(self) -> dict[str, Any]:
        exps = [
            {
                "experiment_id": r["experiment_id"],
                "protocol": r["protocol"],
                "status": r["status"],
                "min_events": r["min_events"],
                "target_brier_diff": r["target_brier_diff"],
                "forecasters": json.loads(r["forecasters_json"]),
                "spec_hash": r["spec_hash"],
                "finalized": r["final_report"] is not None,
            }
            for r in self.db.execute("SELECT * FROM experiments ORDER BY created_at")
        ]
        entries = int(self.db.execute("SELECT count(*) FROM forecast_entries").fetchone()[0])
        clv_n = int(self.db.execute("SELECT count(*) FROM clv_observations").fetchone()[0])
        trials_n = int(self.db.execute("SELECT count(*) FROM experiment_trials").fetchone()[0])
        return {
            "mode": "PAPER_RESEARCH_ONLY",
            "registry_path": str(self.path),
            "experiments": exps,
            "forecast_entries": entries,
            "clv_observations": clv_n,
            "trials_recorded": trials_n,
        }
