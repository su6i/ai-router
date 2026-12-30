#!/usr/bin/env python3
"""scripts/score_guard.py — verify a D-233 review score row exists for a task (T-985).

Stdlib-only helper invoked by scripts/wo_guard.sh when --require-score <TASK_ID>
is passed. Delegates ledger matching to src/scorecard.py:has_review_score().
"""
import argparse
import os
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))
from scorecard import has_review_score  # noqa: E402


def _default_audit_log() -> Path:
    data_dir = os.environ.get("AI_ROUTER_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "audit.log"
    return Path.home() / ".local" / "share" / "agent-projects" / "ai-router" / "data" / "audit.log"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--task", required=True, help="task ID to check in audit.log (e.g. T-985)")
    ap.add_argument(
        "--audit-log",
        default=None,
        help="path to audit.log (defaults to $AI_ROUTER_DATA_DIR/audit.log or vault default)",
    )
    args = ap.parse_args()

    audit_path = Path(args.audit_log) if args.audit_log else _default_audit_log()
    res = has_review_score(audit_path, args.task)

    if res["ok"]:
        latest = res["latest"] or {}
        print(
            f"score_guard: OK task={res['task_id']} count={res['count']} "
            f"latest_model={latest.get('model', '')} latest_quality={latest.get('quality')} "
            f"latest_by={latest.get('by', '')}"
        )
        return 0

    task_display = res["task_id"] or args.task
    print(f"score_guard: FAIL reason={res['reason']} ({res['detail']})", file=sys.stderr)
    print(
        f'  Record a D-233 review score first:\n'
        f'    AI_ROUTER_REVIEWER=<your-id> python3 src/delegate.py --score '
        f'--model <model> --quality <1-5> --task {task_display} '
        f'--score-note "<one-line verdict>"',
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
