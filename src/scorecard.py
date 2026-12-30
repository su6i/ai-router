"""Cross-model comparison over the delegation ledger (D-233).

The ledger already proves a run *finished* — verify_status, attempts,
self_fix_rounds. None of that measures whether the code was any good, so a
reviewer's verdict is recorded here as its own record type and folded into
the same table as the machine-collected numbers.

`cost_usd_equiv` in those records is what a call WOULD have cost on the paid
API while it actually rode a $0 subscription channel. It is a comparison
number only: never billed, never counted against a budget cap.
"""
import datetime
import json
import os
from pathlib import Path

QUALITY_MIN = 1
QUALITY_MAX = 5


def record_review_score(audit_path, model: str, quality: int, note: str,
                         task: str = "") -> dict:
    """Append one reviewer verdict to the ledger and return the record.

    Raises ValueError when quality is outside QUALITY_MIN..QUALITY_MAX.
    """
    if isinstance(quality, bool) or not isinstance(quality, int) or not (QUALITY_MIN <= quality <= QUALITY_MAX):
        raise ValueError(f"quality must be an integer between {QUALITY_MIN} and {QUALITY_MAX} (1-5)")

    reviewer = os.environ.get("AI_ROUTER_REVIEWER", "").strip()
    if not reviewer:
        raise ValueError(
            "AI_ROUTER_REVIEWER must be set to record a review verdict — "
            "an unsigned verdict cannot be written. Set AI_ROUTER_REVIEWER=<your id> and retry."
        )

    path = Path(audit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    rec = {
        "ts": ts,
        "mode": "review",
        "model_asked": model,
        "quality": quality,
        "note": note,
        "task": task,
        # Who stands behind this number. A verdict is the only subjective field
        # in the ledger, so it must be attributable: on 2026-09-04 a worker with
        # shell access wrote a 4/5 for a model and task nobody had reviewed,
        # and an unsigned row is indistinguishable from a fabricated one.
        "by": reviewer,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def has_review_score(audit_path: Path | str, task_id: str) -> dict:
    """Check whether `audit_path` contains a valid D-233 review score for `task_id`.

    Matches JSONL rows with:
    - ``mode == "review"``
    - attributed ``by`` (non-empty string, not ``"unattributed"``)
    - integer ``quality`` in ``QUALITY_MIN..QUALITY_MAX`` (booleans rejected)
    - ``task`` matching ``task_id`` case-insensitively after ``.strip()``

    Malformed JSON lines are skipped safely. Returns a dict with ``ok``,
    ``task_id``, ``count``, ``latest``, ``reason``, and ``detail``.
    """
    raw_task = task_id if isinstance(task_id, str) else ""
    cleaned = raw_task.strip()
    target = cleaned.lower()
    if not target:
        return {
            "ok": False,
            "task_id": "",
            "count": 0,
            "latest": None,
            "reason": "empty_task_id",
            "detail": "task_id must be a non-empty string",
        }

    path = Path(audit_path)
    if not path.exists():
        return {
            "ok": False,
            "task_id": cleaned,
            "count": 0,
            "latest": None,
            "reason": "missing_audit_log",
            "detail": f"audit log not found: {path}",
        }

    matches: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line_str = line.strip()
            if not line_str:
                continue
            try:
                rec = json.loads(line_str)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("mode") != "review":
                continue
            by = rec.get("by")
            if not isinstance(by, str) or not by.strip() or by.strip() == "unattributed":
                continue
            quality = rec.get("quality")
            if (
                isinstance(quality, bool)
                or not isinstance(quality, int)
                or not (QUALITY_MIN <= quality <= QUALITY_MAX)
            ):
                continue
            rec_task = rec.get("task")
            if not isinstance(rec_task, str) or rec_task.strip().lower() != target:
                continue
            matches.append(rec)

    if not matches:
        return {
            "ok": False,
            "task_id": cleaned,
            "count": 0,
            "latest": None,
            "reason": "no_matching_score",
            "detail": f"no valid D-233 review score row for task '{cleaned}' in {path}",
        }

    latest = matches[-1]
    return {
        "ok": True,
        "task_id": cleaned,
        "count": len(matches),
        "latest": {
            "ts": str(latest.get("ts", "")),
            "model": str(latest.get("model_asked") or latest.get("model") or ""),
            "quality": latest.get("quality"),
            "task": str(latest.get("task", "")),
            "by": str(latest.get("by", "")),
            "note": str(latest.get("note", "")),
        },
        "reason": "ok",
        "detail": f"found {len(matches)} valid review score row(s) for task '{cleaned}'",
    }


def show_scorecard(audit_path, since: str | None = None) -> str:
    """Return the per-model comparison table as plain text.

    Groups every ledger record by model_asked. Skips malformed lines rather
    than failing the report, and returns a one-line message when the ledger
    does not exist. A column with no data for a model shows "-", never a
    fabricated 0. `since` filters on the record's YYYY-MM-DD ts prefix.
    """
    path = Path(audit_path)
    if not path.exists():
        return "(no audit.log yet)"

    model_stats = {}
    reviews_by_model = {}
    unsigned_count = 0
    ladder_tracked_runs = 0
    ladder_fallback_runs = 0
    total_timeouts = 0
    total_timeout_quota = 0
    total_rejected = 0
    unlimited_tokens_runs = 0

    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line_str = line.strip()
            if not line_str:
                continue
            try:
                rec = json.loads(line_str)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue

            model = rec.get("model_asked") or rec.get("model")
            if not model:
                continue
            model = str(model)
            mode = rec.get("mode")

            day_str = str(rec.get("ts", ""))[:10]
            if since and day_str < since:
                continue

            if rec.get("mode") == "review":
                by = rec.get("by")
                if not by or by == "unattributed":
                    unsigned_count += 1
                    continue
                quality_val = rec.get("quality")
                if (
                    isinstance(quality_val, (int, float))
                    and not isinstance(quality_val, bool)
                    and QUALITY_MIN <= quality_val <= QUALITY_MAX
                ):
                    reviews_by_model.setdefault(model, []).append(quality_val)
                continue

            stats = model_stats.setdefault(model, {
                "runs": 0,
                "code_runs": 0,
                "unverified_count": 0,
                "scope_violation_count": 0,
                "scope_violation_runs": 0,
                "verify_pass": 0,
                "verify_total": 0,
                "timeouts": 0,
                "timeout_quota": 0,
                "rejected": 0,
                "attempts_sum": 0.0,
                "attempts_count": 0,
                "self_fix_rounds_total": 0,
                "self_fix_rounds_triggered": 0,
                "latency_sum": 0.0,
                "latency_count": 0,
                "has_in_tokens": False,
                "in_tokens": 0,
                "has_out_tokens": False,
                "out_tokens": 0,
                "has_cache_tokens": False,
                "cache_tokens": 0,
                "has_cost_usd": False,
                "cost_usd_sum": 0.0,
                "has_cost_usd_equiv": False,
                "cost_usd_equiv_sum": 0.0,
                "unlimited_tokens_count": 0,
            })
            stats["runs"] += 1

            max_tok = rec.get("max_tokens_per_run")
            unl_reason = rec.get("unlimited_tokens_reason")
            if (isinstance(max_tok, int) and not isinstance(max_tok, bool) and max_tok == 0) or (
                isinstance(unl_reason, str) and unl_reason.strip()
            ):
                stats["unlimited_tokens_count"] += 1
                unlimited_tokens_runs += 1

            rung = rec.get("ladder_rung")
            fb_reason = rec.get("fallback_reason")
            if rung is not None or fb_reason is not None:
                ladder_tracked_runs += 1
                if (isinstance(rung, int) and not isinstance(rung, bool) and rung > 0) or bool(fb_reason):
                    ladder_fallback_runs += 1

            v_status = rec.get("verify_status")
            v_status_upper = v_status.upper() if isinstance(v_status, str) else ""
            if v_status_upper in ("PASS", "FAIL", "WROTE_OUTSIDE_ALLOW_LIST"):
                stats["verify_total"] += 1
                if v_status_upper == "PASS":
                    stats["verify_pass"] += 1
            elif v_status_upper == "TIMEOUT":
                stats["timeouts"] += 1
                total_timeouts += 1
            elif v_status_upper == "TIMEOUT_QUOTA":
                stats["timeouts"] += 1
                stats["timeout_quota"] += 1
                total_timeouts += 1
                total_timeout_quota += 1
            elif v_status_upper == "REJECTED":
                stats["rejected"] += 1
                total_rejected += 1

            svc = rec.get("scope_violation_count")
            sv_list = rec.get("scope_violations")
            if isinstance(svc, int) and not isinstance(svc, bool) and svc > 0:
                stats["scope_violation_count"] += svc
                stats["scope_violation_runs"] += 1
            elif isinstance(sv_list, list) and len(sv_list) > 0:
                stats["scope_violation_count"] += len(sv_list)
                stats["scope_violation_runs"] += 1
            elif v_status_upper == "WROTE_OUTSIDE_ALLOW_LIST":
                stats["scope_violation_count"] += 1
                stats["scope_violation_runs"] += 1

            if mode in ("worker", "agent") and v_status_upper not in ("TIMEOUT", "TIMEOUT_QUOTA", "REJECTED"):
                stats["code_runs"] += 1
                verify_present = rec.get("verify_present")
                if verify_present is None:
                    # Backward compat for a pre-T-954 ledger row: it has no
                    # verify_present key at all, but its verify_status field
                    # already tells us the same thing (SKIPPED == unverified).
                    verify_present = v_status_upper in ("PASS", "FAIL")
                if not verify_present:
                    stats["unverified_count"] += 1

            att = rec.get("attempts")
            if att is not None and isinstance(att, (int, float)) and not isinstance(att, bool):
                stats["attempts_sum"] += att
                stats["attempts_count"] += 1

            sfr = rec.get("self_fix_rounds")
            if sfr is not None and isinstance(sfr, (int, float)) and not isinstance(sfr, bool):
                stats["self_fix_rounds_total"] += 1
                if sfr > 0:
                    stats["self_fix_rounds_triggered"] += 1

            lat = rec.get("latency_s")
            if lat is not None and isinstance(lat, (int, float)) and not isinstance(lat, bool):
                stats["latency_sum"] += lat
                stats["latency_count"] += 1

            in_tok = rec.get("in")
            if in_tok is not None and isinstance(in_tok, (int, float)) and not isinstance(in_tok, bool):
                stats["has_in_tokens"] = True
                stats["in_tokens"] += in_tok

            out_tok = rec.get("out")
            if out_tok is not None and isinstance(out_tok, (int, float)) and not isinstance(out_tok, bool):
                stats["has_out_tokens"] = True
                stats["out_tokens"] += out_tok

            cache_tok = rec.get("cache")
            if cache_tok is not None and isinstance(cache_tok, (int, float)) and not isinstance(cache_tok, bool):
                stats["has_cache_tokens"] = True
                stats["cache_tokens"] += cache_tok

            cost = rec.get("cost_usd")
            if cost is not None and isinstance(cost, (int, float)) and not isinstance(cost, bool):
                stats["has_cost_usd"] = True
                stats["cost_usd_sum"] += cost

            eq = rec.get("cost_usd_equiv")
            if eq is not None and isinstance(eq, (int, float)) and not isinstance(eq, bool):
                stats["has_cost_usd_equiv"] = True
                stats["cost_usd_equiv_sum"] += eq

    all_models = set(m for m, s in model_stats.items() if s["runs"] > 0) | set(
        m for m, q in reviews_by_model.items() if len(q) > 0
    )
    if not all_models:
        return "(no scorecard data yet)"

    headers = [
        "model", "runs", "verify_pass", "%unverified", "timeouts", "scope_violations", "avg_attempts", "self_fix_rate",
        "avg_latency_s", "in_tokens", "out_tokens", "tok/run", "real_usd", "equiv_usd", "quality"
    ]
    rows = []
    for m in sorted(all_models):
        s = model_stats.get(m, {
            "runs": 0,
            "code_runs": 0,
            "unverified_count": 0,
            "scope_violation_count": 0,
            "scope_violation_runs": 0,
            "verify_pass": 0,
            "verify_total": 0,
            "timeouts": 0,
            "timeout_quota": 0,
            "rejected": 0,
            "attempts_sum": 0.0,
            "attempts_count": 0,
            "self_fix_rounds_total": 0,
            "self_fix_rounds_triggered": 0,
            "latency_sum": 0.0,
            "latency_count": 0,
            "has_in_tokens": False,
            "in_tokens": 0,
            "has_out_tokens": False,
            "out_tokens": 0,
            "has_cache_tokens": False,
            "cache_tokens": 0,
            "has_cost_usd": False,
            "cost_usd_sum": 0.0,
            "has_cost_usd_equiv": False,
            "cost_usd_equiv_sum": 0.0,
        })
        q_list = reviews_by_model.get(m, [])

        col_model = m
        col_runs = str(s["runs"])
        col_verify = f"{(s['verify_pass'] / s['verify_total'] * 100):.1f}%" if s["verify_total"] > 0 else "-"
        col_unverified = f"{(s['unverified_count'] / s['code_runs'] * 100):.1f}%" if s["code_runs"] > 0 else "-"
        if s["timeouts"] > 0:
            col_timeouts = (
                f"{s['timeouts']} (quota:{s['timeout_quota']})"
                if s["timeout_quota"] > 0
                else str(s["timeouts"])
            )
        else:
            col_timeouts = "-"
        col_scope = (
            f"{s['scope_violation_count']} ({s['scope_violation_runs']}r)"
            if s["scope_violation_runs"] > 0
            else "-"
        )
        col_attempts = f"{(s['attempts_sum'] / s['attempts_count']):.2f}" if s["attempts_count"] > 0 else "-"
        col_self_fix = (
            f"{(s['self_fix_rounds_triggered'] / s['self_fix_rounds_total'] * 100):.1f}%"
            if s["self_fix_rounds_total"] > 0
            else "-"
        )
        col_latency = f"{(s['latency_sum'] / s['latency_count']):.2f}" if s["latency_count"] > 0 else "-"
        col_in = str(int(round(s["in_tokens"]))) if s["has_in_tokens"] else "-"
        col_out = str(int(round(s["out_tokens"]))) if s["has_out_tokens"] else "-"
        _total_toks = (
            (s["in_tokens"] if s["has_in_tokens"] else 0)
            + (s["out_tokens"] if s["has_out_tokens"] else 0)
            + (s["cache_tokens"] if s["has_cache_tokens"] else 0)
        )
        col_tok_per_run = (
            f"{int(round(_total_toks / s['runs'])):,}"
            if s["runs"] > 0 and (s["has_in_tokens"] or s["has_out_tokens"] or s["has_cache_tokens"])
            else "-"
        )
        col_real = f"{s['cost_usd_sum']:.6f}" if s["has_cost_usd"] else "-"
        col_equiv = f"{s['cost_usd_equiv_sum']:.6f}" if s["has_cost_usd_equiv"] else "-"
        col_quality = f"{(sum(q_list) / len(q_list)):.2f} (n={len(q_list)})" if q_list else "-"

        rows.append([
            col_model, col_runs, col_verify, col_unverified, col_timeouts, col_scope, col_attempts, col_self_fix,
            col_latency, col_in, col_out, col_tok_per_run, col_real, col_equiv, col_quality
        ])

    all_rows = [headers] + rows
    col_widths = [max(len(r[i]) for r in all_rows) for i in range(len(headers))]

    table_lines = [
        "  ".join(headers[i].ljust(col_widths[i]) for i in range(len(headers))),
        "  ".join("-" * col_widths[i] for i in range(len(headers))),
    ]
    for row in rows:
        table_lines.append("  ".join(row[i].ljust(col_widths[i]) for i in range(len(headers))))

    if unsigned_count > 0:
        table_lines.append(f"{unsigned_count} unsigned verdict(s) excluded")
    if ladder_tracked_runs > 0:
        pct = ladder_fallback_runs / ladder_tracked_runs * 100
        table_lines.append(
            f"Ladder fallbacks (off primary $0 rung): {ladder_fallback_runs}/{ladder_tracked_runs} ({pct:.1f}%)"
        )
    if total_timeouts > 0:
        table_lines.append(
            f"Timeouts (excluded from verify_pass): {total_timeouts} (quota-annotated: {total_timeout_quota})"
        )
    if total_rejected > 0:
        table_lines.append(
            f"Rejected pre-dispatch (excluded from verify_pass): {total_rejected}"
        )
    if unlimited_tokens_runs > 0:
        by_model = ", ".join(
            f"{m}={model_stats[m]['unlimited_tokens_count']}"
            for m in sorted(all_models)
            if model_stats.get(m, {}).get("unlimited_tokens_count", 0) > 0
        )
        table_lines.append(
            f"Unlimited token breaker (max_tokens_per_run=0): {unlimited_tokens_runs} run(s) ({by_model})"
        )

    return "\n".join(table_lines)
