"""Read only completed book captures and optional point-in-time evidence."""

import json
import math
import sqlite3
from pathlib import Path
from contextlib import closing


def load(path, run_id=None):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        run = db.execute(
            "SELECT * FROM stream_runs WHERE status='captured' AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1",
            (run_id, run_id),
        ).fetchone()
        if not run:
            raise ValueError("no completed capture")
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM stream_samples WHERE run_id=? ORDER BY sampled_at,id", (run["id"],)
            )
        ]
        return run["id"], rows, json.loads(run["details"] or "{}").get("pairs", {})


def evidence(path):
    if not path:
        return []
    records = []
    with open(path, encoding="utf-8") as file:
        for line in file:
            r = json.loads(line)
            if not r.get("asset_id") or not r.get("condition_id"):
                raise ValueError("missing identity")
            for key in (
                "received_at",
                "source_at",
                "whale_usd",
                "ranked_wallet_usd",
                "sports_probability",
            ):
                if key in ("received_at", "source_at") or key in r:
                    if not math.isfinite(r[key]):
                        raise ValueError("invalid evidence")
            if not 0 <= r.get("sports_probability", 0) <= 1:
                raise ValueError("invalid probability")
            records.append(r)
    return records
