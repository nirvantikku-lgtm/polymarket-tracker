"""Write atomic local reports and emit alert changes to stderr."""

import argparse
import json
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from dashboard import default_databases, performance
from core.config import settings


def publish(root, folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    report = performance(default_databases(root), {}, settings()[2])
    for r in report["strategies"]:
        if r["attempts"] >= 10 and not r["fills"]:
            report["alerts"].append(r["strategy"] + " no fills in at least ten attempts")
        if r["exposure"] and r["missing_close"]:
            report["alerts"].append(r["strategy"] + " open cost and missing pre-event observations")
    encoded = json.dumps(report, indent=2, allow_nan=False)
    for name in ("latest.json", time.strftime("%Y-%m-%d", time.gmtime()) + ".json"):
        with NamedTemporaryFile(mode="w", dir=folder, delete=False) as tmp:
            tmp.write(encoded)
        Path(tmp.name).replace(folder / name)
    return report["alerts"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=".")
    p.add_argument("--out", default="reports")
    p.add_argument("--interval", type=int, default=0)
    args = p.parse_args()
    if args.interval and args.interval < 60:
        p.error("interval must be zero or at least 60 seconds")
    previous = None
    while True:
        alerts = publish(args.root, args.out)
        if alerts != previous:
            print(json.dumps({"at": time.time(), "alerts": alerts}), file=sys.stderr, flush=True)
        previous = alerts
        if not args.interval:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
