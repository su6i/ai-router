#!/usr/bin/env python3
"""src/prometheus_metrics.py — stdlib-only Prometheus exporter for RAG & guard metrics (T-984).

Exports Prometheus text exposition format (0.0.4) with zero third-party dependencies:
- Guard decision counts, block/fail-open rates, anomalies, and malformed lines from
  `src/guard_metrics.py::aggregate_guard_events`.
- RAG collection freshness, chunk/file counts, age, and staleness from
  `src/rag_ingest.py::rag_freshness` (fail-open: sets `ai_router_rag_db_up 0` without
  crashing if the source is missing or raises).

CLI modes:
  --once                        Print exposition text to stdout.
  --write-textfile <path>       Atomically write exposition text to a file.
  --serve --host H --port P     Serve /metrics and /healthz via stdlib HTTPServer.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_SRC_DIR = str(Path(__file__).resolve().parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

import guard_metrics  # noqa: E402

CONTENT_TYPE_PROM = "text/plain; version=0.0.4; charset=utf-8"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9108
DEFAULT_WINDOW_HOURS = 168.0  # 7 days


def escape_label_value(value: str) -> str:
    """Escape a Prometheus label value per exposition format 0.0.4."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_labels(labels: dict[str, str] | None) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{escape_label_value(v)}"' for k, v in labels.items()]
    return "{" + ",".join(parts) + "}"


def _format_number(value: int | float) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    # Keep concise, deterministic float formatting
    return f"{value:.6f}".rstrip("0").rstrip(".") if "." in f"{value:.6f}" else f"{value:.6f}"


def _emit_family(
    lines: list[str],
    name: str,
    mtype: str,
    help_text: str,
    samples: list[tuple[dict[str, str] | None, int | float]],
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {mtype}")
    for labels, value in samples:
        lines.append(f"{name}{_format_labels(labels)} {_format_number(value)}")


def _parse_iso_utc(raw: Any) -> datetime | None:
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


def _window_hours_to_days(window_hours: float | None) -> int | None:
    if window_hours is None or window_hours <= 0:
        return None
    return max(1, math.ceil(window_hours / 24.0))


def _default_rag_freshness() -> dict[str, Any]:
    import rag_ingest  # lazy import so this module remains stdlib-only

    return rag_ingest.rag_freshness()


def collect_guard_samples(
    guard_log: Path | None = None,
    window_hours: float | None = DEFAULT_WINDOW_HOURS,
    now: datetime | None = None,
) -> dict[str, list[tuple[dict[str, str] | None, int | float]]]:
    """Collect Prometheus samples from `guard_metrics.aggregate_guard_events`."""
    window_days = _window_hours_to_days(window_hours)
    report = guard_metrics.aggregate_guard_events(
        log_path=guard_log,
        window_days=window_days,
        now=now,
    )
    guards: dict[str, dict[str, Any]] = report.get("guards") or {}
    anomalies: list[dict[str, Any]] = report.get("anomalies") or []
    anomaly_by_guard: dict[str, set[str]] = {}
    for entry in anomalies:
        g_name = str(entry.get("guard") or "")
        code = str(entry.get("code") or "")
        if g_name and code:
            anomaly_by_guard.setdefault(g_name, set()).add(code)

    events_samples: list[tuple[dict[str, str] | None, int | float]] = []
    block_rate_samples: list[tuple[dict[str, str] | None, int | float]] = []
    fail_open_rate_samples: list[tuple[dict[str, str] | None, int | float]] = []
    has_fo_samples: list[tuple[dict[str, str] | None, int | float]] = []
    all_fo_samples: list[tuple[dict[str, str] | None, int | float]] = []

    for guard_name in sorted(guards):
        g = guards[guard_name]
        for decision in guard_metrics.DECISIONS:
            events_samples.append(
                ({"guard": guard_name, "decision": decision}, int(g.get(decision, 0)))
            )
        block_rate_samples.append(({"guard": guard_name}, float(g.get("block_rate", 0.0))))
        fail_open_rate_samples.append(({"guard": guard_name}, float(g.get("fail_open_rate", 0.0))))
        codes = anomaly_by_guard.get(guard_name, set())
        has_fo_samples.append(({"guard": guard_name}, 1 if "has_fail_open" in codes else 0))
        all_fo_samples.append(({"guard": guard_name}, 1 if "all_fail_open" in codes else 0))

    malformed_total = int(report.get("corrupt_lines", 0))
    return {
        "events_total": events_samples,
        "block_rate": block_rate_samples,
        "fail_open_rate": fail_open_rate_samples,
        "has_fail_open": has_fo_samples,
        "all_fail_open": all_fo_samples,
        "malformed_lines_total": [(None, malformed_total)],
    }


def collect_rag_samples(
    freshness_fn: Callable[[], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, list[tuple[dict[str, str] | None, int | float]]]:
    """Collect Prometheus samples from `rag_ingest.rag_freshness` with fail-open handling."""
    ref_now = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    fn = freshness_fn if freshness_fn is not None else _default_rag_freshness
    try:
        state = fn()
        if not isinstance(state, dict):
            raise TypeError(f"rag_freshness returned {type(state).__name__}, expected dict")
    except Exception:
        return {
            "db_up": [(None, 0)],
            "chunks": [],
            "files": [],
            "age_seconds": [],
            "stale": [],
        }

    chunks_samples: list[tuple[dict[str, str] | None, int | float]] = []
    files_samples: list[tuple[dict[str, str] | None, int | float]] = []
    age_samples: list[tuple[dict[str, str] | None, int | float]] = []
    stale_samples: list[tuple[dict[str, str] | None, int | float]] = []

    for collection in sorted(state):
        col_state = state.get(collection)
        if not isinstance(col_state, dict):
            continue
        labels = {"collection": str(collection)}
        chunks_samples.append((labels, int(col_state.get("chunks") or 0)))
        files_samples.append((labels, int(col_state.get("docs") or 0)))
        stale_samples.append((labels, 1 if col_state.get("stale", True) else 0))

        last_dt = _parse_iso_utc(col_state.get("last_ingest"))
        if last_dt is not None:
            age_s = max(0.0, (ref_now - last_dt).total_seconds())
            age_samples.append((labels, round(age_s, 3)))

    return {
        "db_up": [(None, 1)],
        "chunks": chunks_samples,
        "files": files_samples,
        "age_seconds": age_samples,
        "stale": stale_samples,
    }


def render_metrics(
    guard_log: Path | None = None,
    window_hours: float | None = DEFAULT_WINDOW_HOURS,
    freshness_fn: Callable[[], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> str:
    """Render all guard and RAG metrics in Prometheus 0.0.4 text format."""
    g = collect_guard_samples(guard_log=guard_log, window_hours=window_hours, now=now)
    r = collect_rag_samples(freshness_fn=freshness_fn, now=now)

    lines: list[str] = []
    _emit_family(
        lines,
        "ai_router_guard_events_total",
        "counter",
        "Total guard events observed in the configured lookback window by guard and decision.",
        g["events_total"],
    )
    _emit_family(
        lines,
        "ai_router_guard_block_rate",
        "gauge",
        "Fraction of guard events resulting in block decision (0..1).",
        g["block_rate"],
    )
    _emit_family(
        lines,
        "ai_router_guard_fail_open_rate",
        "gauge",
        "Fraction of guard events resulting in fail_open decision (0..1).",
        g["fail_open_rate"],
    )
    _emit_family(
        lines,
        "ai_router_guard_anomaly_has_fail_open",
        "gauge",
        "1 if the guard recorded at least one fail_open event in the window, else 0.",
        g["has_fail_open"],
    )
    _emit_family(
        lines,
        "ai_router_guard_anomaly_all_fail_open",
        "gauge",
        "1 if 100% of the guard events in the window were fail_open, else 0.",
        g["all_fail_open"],
    )
    _emit_family(
        lines,
        "ai_router_guard_malformed_lines_total",
        "counter",
        "Number of malformed or invalid lines skipped in guard_events.jsonl.",
        g["malformed_lines_total"],
    )
    _emit_family(
        lines,
        "ai_router_rag_db_up",
        "gauge",
        "1 if RAG freshness state could be read successfully, 0 on error/unavailable.",
        r["db_up"],
    )
    _emit_family(
        lines,
        "ai_router_rag_collection_chunks",
        "gauge",
        "Indexed chunk count reported for each RAG collection.",
        r["chunks"],
    )
    _emit_family(
        lines,
        "ai_router_rag_collection_files",
        "gauge",
        "Indexed file/document count reported for each RAG collection.",
        r["files"],
    )
    _emit_family(
        lines,
        "ai_router_rag_collection_age_seconds",
        "gauge",
        "Seconds elapsed since the last successful or attempted ingest for each RAG collection.",
        r["age_seconds"],
    )
    _emit_family(
        lines,
        "ai_router_rag_collection_stale",
        "gauge",
        "1 if the RAG collection is flagged stale, else 0.",
        r["stale"],
    )
    return "\n".join(lines) + "\n"


def write_textfile_atomic(path: Path, content: str) -> None:
    """Atomically write Prometheus textfile output via temp file + os.replace."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def handle_http_request(
    path: str,
    collector: Callable[[], str],
) -> tuple[int, str, bytes]:
    """Pure routing helper for /metrics and /healthz (host/socket independent)."""
    route = path.split("?", 1)[0]
    if route == "/healthz":
        return (200, "text/plain; charset=utf-8", b"ok\n")
    if route == "/metrics":
        body = collector().encode("utf-8")
        return (200, CONTENT_TYPE_PROM, body)
    return (404, "text/plain; charset=utf-8", b"not found\n")


def make_http_handler(collector: Callable[[], str]) -> type[BaseHTTPRequestHandler]:
    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            status, content_type, body = handle_http_request(self.path, collector)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return MetricsHandler


def serve(
    host: str,
    port: int,
    guard_log: Path | None = None,
    window_hours: float | None = DEFAULT_WINDOW_HOURS,
    freshness_fn: Callable[[], dict[str, Any]] | None = None,
) -> None:
    """Run the stdlib HTTP exporter serving /metrics and /healthz."""
    def _collect() -> str:
        return render_metrics(
            guard_log=guard_log,
            window_hours=window_hours,
            freshness_fn=freshness_fn,
        )

    handler = make_http_handler(_collect)
    server = ThreadingHTTPServer((host, port), handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export ai-router guard and RAG metrics in Prometheus 0.0.4 text format."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="Print metrics to stdout and exit.")
    mode.add_argument(
        "--write-textfile",
        type=Path,
        default=None,
        help="Atomically write metrics to a node_exporter textfile path.",
    )
    mode.add_argument(
        "--serve",
        action="store_true",
        help="Run an HTTP server exposing /metrics and /healthz.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host for --serve (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port for --serve (default: 9108)")
    parser.add_argument("--guard-log", type=Path, default=None, help="Override path to guard_events.jsonl")
    parser.add_argument(
        "--window-hours",
        type=float,
        default=DEFAULT_WINDOW_HOURS,
        help="Guard lookback window in hours (rounded up to whole days; 0 = all time; default: 168).",
    )
    args = parser.parse_args(argv)

    if args.once:
        sys.stdout.write(render_metrics(guard_log=args.guard_log, window_hours=args.window_hours))
        return 0
    if args.write_textfile is not None:
        text = render_metrics(guard_log=args.guard_log, window_hours=args.window_hours)
        write_textfile_atomic(args.write_textfile, text)
        return 0
    if args.serve:
        serve(
            host=args.host,
            port=args.port,
            guard_log=args.guard_log,
            window_hours=args.window_hours,
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
