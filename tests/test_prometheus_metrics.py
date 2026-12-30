"""Host-independent tests for T-984: Prometheus text exposition exporter and monitoring config."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import prometheus_metrics as pm  # noqa: E402


def test_escape_label_value():
    raw = 'a\\b"c\nd'
    assert pm.escape_label_value(raw) == 'a\\\\b\\"c\\nd'


def test_render_metrics_guard_and_rag_happy_path(tmp_path):
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=2)).isoformat()
    log_path = tmp_path / "guard_events.jsonl"
    log_path.write_text(
        "\n".join([
            json.dumps({"ts": recent, "guard": 'g"1\\a', "decision": "pass", "reason": "ok"}),
            json.dumps({"ts": recent, "guard": 'g"1\\a', "decision": "block", "reason": "deny"}),
            json.dumps({"ts": recent, "guard": 'g"1\\a', "decision": "fail_open", "reason": "err"}),
            json.dumps({"ts": recent, "guard": "all_fo", "decision": "fail_open", "reason": "err"}),
            "{not-valid-json",
        ])
        + "\n",
        encoding="utf-8",
    )

    def fake_freshness():
        return {
            "rules": {
                "last_ingest": (now - timedelta(seconds=90)).isoformat(),
                "status": "ok",
                "docs": 12,
                "chunks": 140,
                "stale": False,
            },
            "code": {
                "last_ingest": None,
                "status": "failed",
                "docs": 0,
                "chunks": 0,
                "stale": True,
            },
        }

    text = pm.render_metrics(
        guard_log=log_path,
        window_hours=168.0,
        freshness_fn=fake_freshness,
        now=now,
    )

    assert "# HELP ai_router_guard_events_total" in text
    assert "# TYPE ai_router_guard_events_total counter" in text
    assert 'ai_router_guard_events_total{guard="g\\"1\\\\a",decision="block"} 1' in text
    assert 'ai_router_guard_events_total{guard="g\\"1\\\\a",decision="fail_open"} 1' in text
    assert 'ai_router_guard_anomaly_has_fail_open{guard="g\\"1\\\\a"} 1' in text
    assert 'ai_router_guard_anomaly_all_fail_open{guard="g\\"1\\\\a"} 0' in text
    assert 'ai_router_guard_anomaly_all_fail_open{guard="all_fo"} 1' in text
    assert "ai_router_guard_malformed_lines_total 1" in text

    assert "ai_router_rag_db_up 1" in text
    assert 'ai_router_rag_collection_chunks{collection="rules"} 140' in text
    assert 'ai_router_rag_collection_files{collection="rules"} 12' in text
    assert 'ai_router_rag_collection_age_seconds{collection="rules"} 90' in text
    assert 'ai_router_rag_collection_stale{collection="rules"} 0' in text
    assert 'ai_router_rag_collection_stale{collection="code"} 1' in text
    assert 'ai_router_rag_collection_age_seconds{collection="code"}' not in text


def test_render_metrics_rag_db_down_fail_open(tmp_path):
    empty_log = tmp_path / "missing.jsonl"

    def boom():
        raise RuntimeError("postgres unreachable")

    text = pm.render_metrics(guard_log=empty_log, freshness_fn=boom)
    assert "ai_router_rag_db_up 0" in text
    assert "ai_router_rag_collection_chunks{" not in text
    assert "ai_router_guard_malformed_lines_total 0" in text


def test_write_textfile_atomic(tmp_path):
    target = tmp_path / "nested" / "ai_router.prom"
    pm.write_textfile_atomic(target, "ai_router_rag_db_up 1\n")
    assert target.read_text(encoding="utf-8") == "ai_router_rag_db_up 1\n"
    leftovers = [p for p in target.parent.iterdir() if p != target]
    assert leftovers == []


def test_http_routing_metrics_and_healthz():
    def collector() -> str:
        return "ai_router_rag_db_up 1\n"

    status, ctype, body = pm.handle_http_request("/healthz", collector)
    assert status == 200
    assert "text/plain" in ctype
    assert body == b"ok\n"

    status, ctype, body = pm.handle_http_request("/metrics?foo=1", collector)
    assert status == 200
    assert ctype == pm.CONTENT_TYPE_PROM
    assert body == b"ai_router_rag_db_up 1\n"

    status, _, body = pm.handle_http_request("/unknown", collector)
    assert status == 404
    assert b"not found" in body


def test_grafana_dashboard_json_valid():
    dashboard_path = ROOT / "monitoring" / "grafana" / "dashboards" / "ai-router-rag-guards.json"
    data = json.loads(dashboard_path.read_text(encoding="utf-8"))
    assert data["title"] == "AI-Router — RAG & Guards"
    panels = data["panels"]
    assert isinstance(panels, list) and len(panels) >= 4
    exprs = " ".join(t.get("expr", "") for p in panels for t in p.get("targets", []))
    assert "ai_router_guard_block_rate" in exprs
    assert "ai_router_guard_fail_open_rate" in exprs
    assert "ai_router_rag_collection_chunks" in exprs
    assert "ai_router_rag_collection_age_seconds" in exprs
