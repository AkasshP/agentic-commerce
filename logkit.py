"""Run log (ARCHITECTURE.md section 7.8). Owner: Akassh.

log_event appends one JSON line to runs/log.jsonl.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

try:
    from config import RUNS_DIR
except ImportError:  # config.py (Aruna) not written yet
    RUNS_DIR = "runs"


def log_path() -> str:
    return os.path.join(RUNS_DIR, "log.jsonl")


def log_event(run_id: str, agent: str, tool: str, args: dict, result: dict, tx: str | None = None) -> None:
    os.makedirs(RUNS_DIR, exist_ok=True)
    line = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_id": run_id,
        "agent": agent,
        "tool": tool,
        "args": args,
        "result": result,
        "tx": tx,
    }
    with open(log_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(line, default=str) + "\n")
