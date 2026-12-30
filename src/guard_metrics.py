#!/usr/bin/env python3
"""src/guard_metrics.py — aggregate guard decision & fail-open observability metrics (T-978).

Reads structured JSONL events emitted by `hooks/guard_log.py` from
`<vault>/data/guard_events.jsonl` (overridable via `AI_ROUTER_GUARD_EVENTS_LOG`
or an explicit `log_path` argument).
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DECISIONS = ("pass", "warn", "block", "fail_open")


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


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def aggregate_guard_events(
    log_path: Path | None = None,
    window_days: int | None = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate guard events JSONL into per-guard counts, rates, and anomalies."""
    path = Path(log_path).expanduser() if log_path is not None else default_guard_events_path()
    report: dict[str, Any] = {
        "log_path": str(path),
        "exists": path.is_file(),
        "window_days": window_days,
        "corrupt_lines": 0,
        "total_events": 0,
        "total_fail_open": 0,
        "guards": {},
        "anomalies": [],
    }
    if not path.is_file():
        return report

    ref_now = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=window_days) if window_days is not None else None

    counts: dict[str, dict[str, int]] = {}
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        report["exists"] = False
        return report

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            report["corrupt_lines"] += 1
            continue
        if not isinstance(obj, dict):
            report["corrupt_lines"] += 1
            continue

        ts = _parse_ts(obj.get("ts"))
        if cutoff is not None:
            if ts is None or ts < cutoff:
                continue

        guard = str(obj.get("guard") or "").strip()
        decision = str(obj.get("decision") or "").strip()
        if not guard or decision not in DECISIONS:
            report["corrupt_lines"] += 1
            continue

        bucket = counts.setdefault(guard, {d: 0 for d in DECISIONS})
        bucket[decision] += 1

    guards_out: dict[str, dict[str, Any]] = {}
    anomalies: list[dict[str, str]] = []
    total_events = 0
    total_fail_open = 0

    for guard in sorted(counts):
        c = counts[guard]
        total = sum(c.values())
        total_events += total
        total_fail_open += c["fail_open"]
        block_rate = (c["block"] / total) if total else 0.0
        fail_open_rate = (c["fail_open"] / total) if total else 0.0
        guards_out[guard] = {
            "pass": c["pass"],
            "warn": c["warn"],
            "block": c["block"],
            "fail_open": c["fail_open"],
            "total": total,
            "block_rate": round(block_rate, 4),
            "fail_open_rate": round(fail_open_rate, 4),
        }
        if total > 0 and c["fail_open"] == total:
            anomalies.append({
                "guard": guard,
                "code": "all_fail_open",
                "detail": f"100% fail-open ({c['fail_open']}/{total})",
            })
        elif c["fail_open"] > 0:
            anomalies.append({
                "guard": guard,
                "code": "has_fail_open",
                "detail": f"{c['fail_open']}/{total} fail-open ({fail_open_rate * 100:.1f}%)",
            })

    report["total_events"] = total_events
    report["total_fail_open"] = total_fail_open
    report["guards"] = guards_out
    report["anomalies"] = anomalies
    return report


def format_guard_metrics(report: dict[str, Any]) -> str:
    """Format an aggregated guard metrics report as a concise human-readable table."""
    window = f"last {report['window_days']}d" if report.get("window_days") is not None else "all time"
    if not report.get("exists"):
        return f"Guard metrics ({window}): log file missing ({report['log_path']})"

    lines = [
        f"Guard metrics ({window}) — {report['log_path']}",
        f"Total events: {report['total_events']} | fail_open: {report['total_fail_open']} | corrupt lines: {report['corrupt_lines']}",
    ]
    guards = report.get("guards") or {}
    if not guards:
        lines.append("  (no guard events in window)")
        return "\n".join(lines)

    lines.append(
        f"  {'guard':<24} {'total':>6} {'pass':>6} {'warn':>6} {'block':>6} {'fail_o':>6} {'blk%':>7} {'fo%':>7}"
    )
    for name, g in guards.items():
        lines.append(
            f"  {name:<24} {g['total']:>6} {g['pass']:>6} {g['warn']:>6} {g['block']:>6} "
            f"{g['fail_open']:>6} {g['block_rate'] * 100:>6.1f}% {g['fail_open_rate'] * 100:>6.1f}%"
        )

    anomalies = report.get("anomalies") or []
    if anomalies:
        lines.append("Anomalies:")
        for a in anomalies:
            lines.append(f"  - {a['guard']} [{a['code']}]: {a['detail']}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Aggregate guard decision and fail-open metrics.")
    parser.add_argument("--path", type=Path, default=None, help="Path to guard_events.jsonl")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (0 = all time)")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()

    window = None if args.days == 0 else args.days
    report = aggregate_guard_events(log_path=args.path, window_days=window)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_guard_metrics(report))


if __name__ == "__main__":
    main()
