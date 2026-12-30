"""Optional settings shared by paper runners and offline analysis."""

import json
import os
from pathlib import Path
from risk_guard import RiskLimits


def settings():
    path = os.getenv("TRACKER_SETTINGS")
    values = json.loads(Path(path).read_text()) if path else {}
    unknown = set(values) - {"risk", "kill_switch_file", "stale_seconds", "draws"}
    if unknown:
        raise ValueError(f"Unknown settings: {sorted(unknown)}")
    limits = RiskLimits(**values.get("risk", {}))
    limits.validate()
    stale = int(values.get("stale_seconds", 900))
    draws = int(values.get("draws", 1000))
    if not 100 <= draws <= 10000 or stale <= 0:
        raise ValueError("Invalid draws or stale_seconds")
    return limits, values.get("kill_switch_file"), stale, draws
