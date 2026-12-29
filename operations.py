"""Operational diagnostics for paper-only services; no exchange credentials."""
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from research import iso

def health_report(ledger,now=None,scan_max_age=180,stream_max_age=45):
    now=time.time() if now is None else now
    newest=ledger.db.execute("SELECT * FROM scan_runs ORDER BY completed_at DESC,id DESC LIMIT 1").fetchone()
    good=ledger.db.execute("SELECT max(completed_at) FROM scan_runs WHERE status='ok'").fetchone()[0]
    age=now-good if good is not None else None
    scan={"status":"healthy" if age is not None and 0<=age<=scan_max_age else "stale_or_missing",
          "last_success_at":iso(good) if good is not None else None,
          "seconds_since_success":round(age,2) if age is not None else None,
          "latest_status":newest["status"] if newest else None}
    if newest and newest["status"]!="ok": scan["latest_error"]=json.loads(newest["summary"]).get("error")
    table=ledger.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stream_samples'").fetchone()
    stream_at=None; current=None
    if table:
        current=ledger.db.execute("SELECT id,status,started_at FROM stream_runs ORDER BY id DESC LIMIT 1").fetchone()
        if current:
            stream_at=ledger.db.execute("SELECT max(sampled_at) FROM stream_samples WHERE run_id=?",(current["id"],)).fetchone()[0]
    sage=now-stream_at if stream_at is not None else None
    stream={"status":"healthy" if current and current["status"]=="running" and sage is not None and 0<=sage<=stream_max_age else "stale_or_missing",
            "latest_run":current["id"] if current else None,"latest_run_status":current["status"] if current else None,
            "latest_sample_at":iso(stream_at) if stream_at is not None else None,
            "seconds_since_sample":round(sage,2) if sage is not None else None}
    return {"mode":"PAPER_ONLY","checked_at":iso(now),"scan":scan,"stream":stream,
            "note":"Freshness indicates recent data, not guaranteed uptime, accuracy, or profitability."}


def backup_database(ledger,path):
    """SQLite online backup: consistent snapshot even with WAL/concurrent readers."""
    target=Path(path)
    if target.exists(): raise FileExistsError("backup destination exists; choose a new filename")
    target.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".paper-backup-",dir=target.parent)
    os.close(fd)
    try:
        with sqlite3.connect(tmp) as dest:
            ledger.db.backup(dest)
            check=dest.execute("PRAGMA integrity_check").fetchone()[0]
            if check!="ok": raise RuntimeError(f"backup integrity check failed: {check}")
        # Link fails if the destination appeared after the initial check.
        os.link(tmp,target)
        return {"backup":str(target),"bytes":target.stat().st_size,"integrity":"ok"}
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
