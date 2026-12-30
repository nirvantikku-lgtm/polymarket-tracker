"""Separate append-only experiment registry DB. Never modifies paper or lab ledgers."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence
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
    min_events INTEGER NOT NULL CHECK(min_events > 0),
    target_brier_diff REAL NOT NULL CHECK(target_brier_diff > 0),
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
    cluster_id TEXT NOT NULL DEFAULT '',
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
WHEN NEW.experiment_id != OLD.experiment_id
 OR NEW.created_at != OLD.created_at
 OR NEW.protocol != OLD.protocol
 OR NEW.description != OLD.description
 OR NEW.forecasters_json != OLD.forecasters_json
 OR NEW.cluster_rule != OLD.cluster_rule
 OR NEW.min_events != OLD.min_events
 OR NEW.target_brier_diff != OLD.target_brier_diff
 OR NEW.status != OLD.status
 OR NEW.spec_json != OLD.spec_json
 OR NEW.spec_hash != OLD.spec_hash
 OR OLD.final_report IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'experiment specification is locked'); END;
CREATE TRIGGER IF NOT EXISTS forecast_entries_no_delete
BEFORE DELETE ON forecast_entries
BEGIN SELECT RAISE(ABORT, 'forecast_entries is append-only'); END;
CREATE TRIGGER IF NOT EXISTS forecast_entries_no_reconfigure
BEFORE UPDATE ON forecast_entries
WHEN NEW.experiment_id != OLD.experiment_id
 OR NEW.forecaster != OLD.forecaster
 OR NEW.event_id != OLD.event_id
 OR NEW.condition_id != OLD.condition_id
 OR NEW.asset_id != OLD.asset_id
 OR NEW.outcome != OLD.outcome
 OR NEW.rules_hash != OLD.rules_hash
 OR NEW.cutoff_at IS NOT OLD.cutoff_at
 OR NEW.observed_at != OLD.observed_at
 OR NEW.cluster_id != OLD.cluster_id
 OR NEW.probability != OLD.probability
 OR NEW.baseline_mid != OLD.baseline_mid
 OR NEW.source_tag != OLD.source_tag
 OR NEW.evidence_json != OLD.evidence_json
 OR (OLD.payout IS NULL AND NEW.payout IS NULL AND NEW.verified_at IS NOT OLD.verified_at)
 OR (OLD.payout IS NOT NULL AND (NEW.payout IS NOT OLD.payout OR NEW.verified_at IS NOT OLD.verified_at))
BEGIN SELECT RAISE(ABORT, 'frozen forecast entry cannot be modified'); END;
CREATE TRIGGER IF NOT EXISTS clv_observations_no_delete
BEFORE DELETE ON clv_observations
BEGIN SELECT RAISE(ABORT, 'clv_observations is append-only'); END;
CREATE TRIGGER IF NOT EXISTS clv_observations_no_update
BEFORE UPDATE ON clv_observations
BEGIN SELECT RAISE(ABORT, 'clv_observations is immutable'); END;
CREATE TRIGGER IF NOT EXISTS experiment_trials_no_delete
BEFORE DELETE ON experiment_trials
BEGIN SELECT RAISE(ABORT, 'experiment_trials cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS experiment_trials_no_update
BEFORE UPDATE ON experiment_trials
BEGIN SELECT RAISE(ABORT, 'experiment_trials is immutable'); END;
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
        # Refuse to initialize inside an existing paper/lab ledger file.
        existing = {
            r[0]
            for r in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('signals','ledger_migrations')"
            )
        }
        if existing:
            self.db.close()
            raise ValueError(f"refusing to open ledger database as experiment registry: {self.path}")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(REGISTRY_SCHEMA)

    def __enter__(self) -> Registry:
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    @contextmanager
    def tx(self) -> Iterator[None]:
        """Explicit BEGIN IMMEDIATE transaction (required under isolation_level=None)."""
        if self.read_only:
            raise PermissionError("registry is read-only")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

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
        if int(min_events) <= 0 or not math.isfinite(target_brier_diff) or target_brier_diff <= 0:
            raise ValueError("min_events and target_brier_diff must be positive")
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
        with self.tx():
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
        with self.tx():
            exp = self.db.execute(
                "SELECT forecasters_json FROM experiments WHERE experiment_id=?", (experiment_id,)
            ).fetchone()
            if exp is None:
                raise ValueError(f"unknown experiment: {experiment_id}")
            allowed = set(json.loads(exp["forecasters_json"]))
            for e in entries:
                fc = str(e["forecaster"])
                if fc not in allowed:
                    raise ValueError(f"forecaster not registered in {experiment_id}: {fc}")
                p_val = float(e["probability"])
                b_val = float(e["baseline_mid"])
                if not (math.isfinite(p_val) and 0.0 < p_val < 1.0):
                    raise ValueError(f"invalid probability: {p_val}")
                if not (math.isfinite(b_val) and 0.0 < b_val < 1.0):
                    raise ValueError(f"invalid baseline_mid: {b_val}")
                raw_y = e.get("payout")
                if raw_y is not None:
                    if isinstance(raw_y, bool) or not math.isfinite(float(raw_y)):
                        raise ValueError("invalid payout value")
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO forecast_entries
                    (experiment_id,forecaster,event_id,condition_id,asset_id,outcome,rules_hash,
                     cutoff_at,observed_at,cluster_id,probability,baseline_mid,source_tag,
                     payout,verified_at,evidence_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        experiment_id,
                        fc,
                        str(e["event_id"]),
                        str(e["condition_id"]),
                        str(e["asset_id"]),
                        str(e["outcome"]),
                        str(e["rules_hash"]),
                        e.get("cutoff_at"),
                        float(e["observed_at"]),
                        str(e["cluster_id"]),
                        p_val,
                        b_val,
                        str(e["source_tag"]),
                        float(raw_y) if raw_y is not None else None,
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
        *,
        rules_hash: str | None = None,
        source_tag: str | None = None,
        observed_at: float | None = None,
    ) -> int:
        if self.read_only:
            raise PermissionError("registry is read-only")
        if (
            isinstance(payout, bool)
            or isinstance(verified_at, bool)
            or not (math.isfinite(payout) and 0.0 <= payout <= 1.0)
            or not math.isfinite(verified_at)
        ):
            raise ValueError("invalid payout or verified_at")
        sql = (
            "UPDATE forecast_entries SET payout=?, verified_at=? "
            "WHERE experiment_id=? AND event_id=? AND condition_id=? AND asset_id=? "
            "AND observed_at <= ? AND payout IS NULL"
        )
        params: list[Any] = [
            float(payout),
            float(verified_at),
            experiment_id,
            event_id,
            condition_id,
            asset_id,
            float(verified_at),
        ]
        if rules_hash is not None:
            sql += " AND rules_hash=?"
            params.append(rules_hash)
        if source_tag is not None:
            sql += " AND source_tag=?"
            params.append(source_tag)
        if observed_at is not None:
            sql += " AND observed_at=?"
            params.append(float(observed_at))
        with self.tx():
            cur = self.db.execute(sql, params)
        return cur.rowcount

    def record_clv(self, rows: Sequence[dict[str, Any]], experiment_id: str | None = None) -> int:
        if self.read_only:
            raise PermissionError("registry is read-only")
        added = 0
        with self.tx():
            for r in rows:
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO clv_observations
                    (source_db,record_key,close_source,experiment_id,event_id,condition_id,
                     asset_id,outcome,cluster_id,cutoff_at,close_quality,close_source_at,
                     close_prob,entry_mid,entry_effective,clv_pts_gross,clv_pts_net,clv_logit,
                     clv_ev,fee_drag_pts,external_age_to_start_seconds,payout,recorded_at,details_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(r["source_db"]),
                        str(r["record_key"]),
                        str(r["close_source"]),
                        experiment_id,
                        str(r["event_id"]),
                        str(r["condition_id"]),
                        str(r["asset_id"]),
                        str(r["outcome"]),
                        str(r.get("cluster_id") or ""),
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
                "estimate": estimate,
                "at": ts,
            }
        )
        with self.tx():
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
