#!/usr/bin/env python3
"""hooks/guard_log.py — zero-dependency structured JSONL logger for guard hooks.

Records every guard decision (`pass`, `warn`, `block`) and every fail-open error
(`fail_open`, with `error_type` and truncated `error`) to:

    $AI_ROUTER_GUARD_EVENTS_LOG
    or <vault_root>/data/guard_events.jsonl

where <vault_root> is $AI_ROUTER_DATA_DIR or ~/.local/share/agent-projects/ai-router.

Logging is strictly best-effort and must never crash or block a hook.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_DECISIONS = frozenset({"block", "pass", "warn", "fail_open"})
MAX_STR_LEN = 300


def default_guard_events_path() -> Path:
    env_log = os.environ.get("AI_ROUTER_GUARD_EVENTS_LOG")
    if env_log:
        return Path(env_log).expanduser()
    env_dir = os.environ.get("AI_ROUTER_DATA_DIR")
    if env_dir:
        vault = Path(env_dir).expanduser()
    else:
        vault = Path.home() / ".local" / "share" / "agent-projects" / "ai-router"
    return vault / "data" / "guard_events.jsonl"


def _truncate(value: Any, limit: int = MAX_STR_LEN) -> str:
    text = str(value).replace("\n", " ").strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def log_guard_event(
    guard: str,
    decision: str,
    reason: str = "",
    *,
    error: BaseException | str | None = None,
    error_type: str | None = None,
    extra: dict[str, Any] | None = None,
    log_path: str | Path | None = None,
) -> None:
    """Append one structured JSONL event for a guard decision or fail-open."""
    try:
        dec = decision if decision in VALID_DECISIONS else "warn"
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "guard": str(guard),
            "decision": dec,
            "reason": _truncate(reason) if reason else "",
        }
        if error is not None or error_type is not None or dec == "fail_open":
            if error_type:
                record["error_type"] = _truncate(error_type, 100)
            elif isinstance(error, BaseException):
                record["error_type"] = type(error).__name__
            else:
                record["error_type"] = "UnknownError"
            if error is not None:
                record["error"] = _truncate(error)
            else:
                record["error"] = ""
        if extra:
            for k, v in extra.items():
                if k not in ("ts", "guard", "decision"):
                    record[k] = v

        target = Path(log_path).expanduser() if log_path is not None else default_guard_events_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass
