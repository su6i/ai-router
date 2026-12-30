"""Host-independent tests for T-978: guard fail-open logging, metrics aggregation, and doctor check."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = ROOT / "hooks"
AGY_HOOKS_DIR = HOOKS_DIR / "agy"
SRC_DIR = ROOT / "src"

for p in (str(SRC_DIR), str(HOOKS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import doctor  # noqa: E402
import guard_log  # noqa: E402
import guard_metrics  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _read_events(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── hooks/guard_log.py ──────────────────────────────────────────────────────

def test_guard_log_writes_valid_jsonl_and_truncates_error(monkeypatch, tmp_path):
    log_path = tmp_path / "events.jsonl"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(log_path))

    guard_log.log_guard_event("my_guard", "pass", "ok")
    guard_log.log_guard_event(
        "my_guard",
        "fail_open",
        "boom",
        error=ValueError("x" * 500),
        extra={"tool": "Read", "decision": "should_not_override"},
    )

    events = _read_events(log_path)
    assert len(events) == 2

    e0 = events[0]
    assert e0["guard"] == "my_guard"
    assert e0["decision"] == "pass"
    assert e0["reason"] == "ok"
    assert e0["ts"].endswith("+00:00")
    assert "error_type" not in e0

    e1 = events[1]
    assert e1["guard"] == "my_guard"
    assert e1["decision"] == "fail_open"
    assert e1["error_type"] == "ValueError"
    assert len(e1["error"]) == guard_log.MAX_STR_LEN
    assert e1["error"].endswith("...")
    assert e1["tool"] == "Read"


def test_guard_log_never_raises_on_unwritable_path(tmp_path):
    # Directory path where a file is expected triggers OSError on open()
    bad_path = tmp_path / "as_dir"
    bad_path.mkdir()
    guard_log.log_guard_event("g", "fail_open", "err", error=RuntimeError("boom"), log_path=bad_path)


# ── hooks/code_lookup_gate.py ───────────────────────────────────────────────

def test_code_lookup_gate_logs_fail_open_on_corrupt_transcript(monkeypatch, tmp_path):
    events_log = tmp_path / "guard_events.jsonl"
    lookup_log = tmp_path / "lookup.log"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(events_log))
    monkeypatch.setenv("AI_ROUTER_LOOKUP_GATE_LOG", str(lookup_log))
    monkeypatch.delenv("AI_ROUTER_LOOKUP_GATE", raising=False)

    big_file = tmp_path / "big.py"
    big_file.write_text("x = 1\n" * 2000, encoding="utf-8")
    corrupt_tx = tmp_path / "corrupt.jsonl"
    corrupt_tx.write_text("not json at all\nalso broken\n", encoding="utf-8")

    mod = _load_module("code_lookup_gate_t978", HOOKS_DIR / "code_lookup_gate.py")
    payload = {
        "session_id": "s-corrupt",
        "tool_name": "Read",
        "tool_input": {"file_path": str(big_file)},
        "transcript_path": str(corrupt_tx),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mod.main()

    events = _read_events(events_log)
    assert len(events) == 1
    assert events[0]["guard"] == "code_lookup_gate"
    assert events[0]["decision"] == "fail_open"
    assert events[0]["reason"] == "transcript_parse_failed"
    assert events[0]["error_type"] == "ValueError"


def test_code_lookup_gate_logs_fail_open_on_invalid_stdin(monkeypatch, tmp_path):
    events_log = tmp_path / "guard_events.jsonl"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(events_log))
    mod = _load_module("code_lookup_gate_bad_stdin", HOOKS_DIR / "code_lookup_gate.py")
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not-json"))
    mod.main()

    events = _read_events(events_log)
    assert len(events) == 1
    assert events[0]["decision"] == "fail_open"
    assert events[0]["reason"] == "invalid_stdin_json"


def test_code_lookup_gate_logs_block_and_pass(monkeypatch, tmp_path, capsys):
    events_log = tmp_path / "guard_events.jsonl"
    lookup_log = tmp_path / "lookup.log"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(events_log))
    monkeypatch.setenv("AI_ROUTER_LOOKUP_GATE_LOG", str(lookup_log))
    monkeypatch.delenv("AI_ROUTER_LOOKUP_GATE", raising=False)

    big_file = tmp_path / "repo" / "big.py"
    big_file.parent.mkdir(parents=True)
    big_file.write_text("x = 1\n" * 2000, encoding="utf-8")
    tx = tmp_path / "tx.jsonl"
    tx.write_text(json.dumps({"type": "assistant", "message": {"content": []}}) + "\n", encoding="utf-8")

    mod = _load_module("code_lookup_gate_decisions", HOOKS_DIR / "code_lookup_gate.py")
    monkeypatch.setattr(mod, "_repo_has_chunks", lambda _repo: True)

    payload = {
        "session_id": f"s-bp-{uuid.uuid4().hex}",
        "tool_name": "Read",
        "tool_input": {"file_path": str(big_file)},
        "transcript_path": str(tx),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mod.main()
    assert "deny" in capsys.readouterr().out

    # Second attempt passes
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mod.main()
    assert capsys.readouterr().out.strip() == ""

    events = _read_events(events_log)
    assert [e["decision"] for e in events] == ["block", "pass"]
    assert events[1]["reason"] == "second_attempt"


# ── hooks/layer_guard.py ────────────────────────────────────────────────────

def test_layer_guard_logs_fail_open_and_decisions(monkeypatch, tmp_path, capsys):
    events_log = tmp_path / "guard_events.jsonl"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(events_log))
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SU6I_LAYER2", raising=False)

    mod = _load_module("layer_guard_t978", HOOKS_DIR / "layer_guard.py")
    monkeypatch.setattr(mod, "LOG_PATH", tmp_path / "layer-guard.jsonl")

    # 1. Corrupt stdin -> fail_open
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-json"))
    mod.main()

    # 2. Corrupt policy JSON -> fail_open (policy_load_failed) + deny
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "delegation_policy.json").write_text("{corrupt", encoding="utf-8")
    payload = {"tool_name": "mcp__ai-router__delegate_worker", "session_id": "s1", "cwd": str(tmp_path)}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mod.main()
    capsys.readouterr()

    # 3. Layer 2 exempt -> pass
    monkeypatch.setenv("SU6I_LAYER2", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mod.main()
    monkeypatch.delenv("SU6I_LAYER2", raising=False)

    # 4. L1 exhausted -> warn
    now_iso = datetime.now(timezone.utc).isoformat()
    (data_dir / "delegation_policy.json").write_text(
        json.dumps({
            "enforce_layer2": True,
            "allow_architect_as_reviewer_when_l1_exhausted": True,
            "worker_ladder": [{"channel": "agy", "model": "gemini-flash", "cost": "free"}],
            "probe_cache_ttl_s": 300,
        }),
        encoding="utf-8",
    )
    (data_dir / "quota_probe.json").write_text(
        json.dumps({
            "probed_at": now_iso,
            "ladder": [{"channel": "agy", "model": "gemini-flash", "status": "exhausted", "resets_in": "1h"}],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    mod.main()
    capsys.readouterr()

    events = _read_events(events_log)
    assert [(e["decision"], e["reason"]) for e in events] == [
        ("fail_open", "invalid_stdin_json"),
        ("fail_open", "policy_load_failed"),
        ("block", "direct_top_level_call"),
        ("fail_open", "policy_load_failed"),
        ("pass", "layer2_exempt"),
        ("warn", "l1_exhausted_permit_with_warning"),
    ]


# ── hooks/delegate_nudge.py & hooks/worker_channel_nudge.py ─────────────────

def test_delegate_and_worker_nudges_log_decisions_and_fail_open(monkeypatch, tmp_path, capsys):
    events_log = tmp_path / "guard_events.jsonl"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(events_log))

    dn = _load_module("delegate_nudge_t978", HOOKS_DIR / "delegate_nudge.py")
    monkeypatch.setattr(sys, "stdin", io.StringIO("bad"))
    dn.main()
    big_write = {
        "session_id": f"dn-{uuid.uuid4().hex}",
        "tool_name": "Write",
        "tool_input": {"file_path": "/repo/app.py", "content": "a = 1\n" * 60},
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(big_write)))
    dn.main()
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(big_write)))
    dn.main()

    wn = _load_module("worker_nudge_t978", HOOKS_DIR / "worker_channel_nudge.py")
    monkeypatch.setattr(sys, "stdin", io.StringIO("bad"))
    wn.main()
    agy_cmd = {"session_id": f"wn-{uuid.uuid4().hex}", "tool_name": "Bash", "tool_input": {"command": "agy -p hi"}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(agy_cmd)))
    wn.main()
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(agy_cmd)))
    wn.main()

    events = _read_events(events_log)
    assert [(e["guard"], e["decision"]) for e in events] == [
        ("delegate_nudge", "fail_open"),
        ("delegate_nudge", "block"),
        ("delegate_nudge", "pass"),
        ("worker_channel_nudge", "fail_open"),
        ("worker_channel_nudge", "block"),
        ("worker_channel_nudge", "pass"),
    ]


# ── hooks/agy/pre_tool_guard.py ─────────────────────────────────────────────

def test_agy_pre_tool_guard_logs_fail_open_and_ai_attribution(monkeypatch, tmp_path):
    events_log = tmp_path / "guard_events.jsonl"
    monkeypatch.setenv("AI_ROUTER_GUARD_EVENTS_LOG", str(events_log))
    monkeypatch.delenv("AI_ROUTER_LOOKUP_GATE", raising=False)

    if str(AGY_HOOKS_DIR) not in sys.path:
        sys.path.insert(0, str(AGY_HOOKS_DIR))
    ptg = _load_module("agy_pre_tool_guard_t978", AGY_HOOKS_DIR / "pre_tool_guard.py")

    # Corrupt transcript in read_file gate -> fail_open
    repo_dir = tmp_path / "myrepo"
    (repo_dir / ".git").mkdir(parents=True)
    big = repo_dir / "mod.py"
    big.write_text("z = 1\n" * 2000, encoding="utf-8")
    corrupt_tx = tmp_path / "corrupt_agy.jsonl"
    corrupt_tx.write_text("not-json\n", encoding="utf-8")

    res = ptg.check_code_lookup_read({"transcriptPath": str(corrupt_tx)}, {"Path": str(big)})
    assert res is None

    # AI attribution block & pass
    assert ptg.check_ai_attribution('git commit -m "feat: x\n\nCo-Authored-By: AI <a@b>"') is not None
    assert ptg.check_ai_attribution('git commit -m "feat: clean"') is None

    events = _read_events(events_log)
    assert [(e["guard"], e["decision"]) for e in events] == [
        ("agy_code_lookup_gate", "fail_open"),
        ("agy_ai_attribution", "block"),
        ("agy_ai_attribution", "pass"),
    ]


# ── src/guard_metrics.py ────────────────────────────────────────────────────

def test_guard_metrics_aggregation_window_rates_and_corrupt_lines(tmp_path):
    log_path = tmp_path / "guard_events.jsonl"
    now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    old = (now - timedelta(days=10)).isoformat()
    recent = (now - timedelta(hours=2)).isoformat()

    lines = [
        json.dumps({"ts": recent, "guard": "code_lookup_gate", "decision": "pass", "reason": "ok"}),
        json.dumps({"ts": recent, "guard": "code_lookup_gate", "decision": "block", "reason": "missing"}),
        json.dumps({"ts": recent, "guard": "code_lookup_gate", "decision": "warn", "reason": "slow"}),
        json.dumps({"ts": recent, "guard": "code_lookup_gate", "decision": "fail_open", "reason": "err"}),
        json.dumps({"ts": recent, "guard": "broken_guard", "decision": "fail_open", "reason": "err"}),
        json.dumps({"ts": old, "guard": "old_guard", "decision": "block", "reason": "old"}),
        "{corrupt json line",
        json.dumps({"ts": recent, "guard": "", "decision": "pass"}),
    ]
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rep_7d = guard_metrics.aggregate_guard_events(log_path=log_path, window_days=7, now=now)
    assert rep_7d["exists"] is True
    assert rep_7d["corrupt_lines"] == 2
    assert rep_7d["total_events"] == 5
    assert rep_7d["total_fail_open"] == 2
    assert "old_guard" not in rep_7d["guards"]

    clg = rep_7d["guards"]["code_lookup_gate"]
    assert clg["total"] == 4
    assert clg["block_rate"] == 0.25
    assert clg["fail_open_rate"] == 0.25

    bg = rep_7d["guards"]["broken_guard"]
    assert bg["total"] == 1
    assert bg["fail_open_rate"] == 1.0

    anomalies = {(a["guard"], a["code"]) for a in rep_7d["anomalies"]}
    assert ("code_lookup_gate", "has_fail_open") in anomalies
    assert ("broken_guard", "all_fail_open") in anomalies

    formatted = guard_metrics.format_guard_metrics(rep_7d)
    assert "code_lookup_gate" in formatted
    assert "broken_guard" in formatted
    assert "all_fail_open" in formatted

    rep_all = guard_metrics.aggregate_guard_events(log_path=log_path, window_days=None, now=now)
    assert "old_guard" in rep_all["guards"]
    assert rep_all["total_events"] == 6


def test_guard_metrics_missing_and_empty_log(tmp_path):
    missing = tmp_path / "does_not_exist.jsonl"
    rep_missing = guard_metrics.aggregate_guard_events(log_path=missing)
    assert rep_missing["exists"] is False
    assert rep_missing["total_events"] == 0
    assert "missing" in guard_metrics.format_guard_metrics(rep_missing)

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    rep_empty = guard_metrics.aggregate_guard_events(log_path=empty)
    assert rep_empty["exists"] is True
    assert rep_empty["total_events"] == 0
    assert "(no guard events in window)" in guard_metrics.format_guard_metrics(rep_empty)


# ── src/doctor.py check_guard_metrics ───────────────────────────────────────

def test_doctor_check_guard_metrics_states(tmp_path, capsys):
    missing = tmp_path / "missing.jsonl"
    assert doctor.check_guard_metrics(log_path=missing, window_days=7) is True
    out = capsys.readouterr().out
    assert out.startswith("WARN  guard-metrics")
    assert "not found" in out

    now_iso = datetime.now(timezone.utc).isoformat()
    clean = tmp_path / "clean.jsonl"
    clean.write_text(
        json.dumps({"ts": now_iso, "guard": "layer_guard", "decision": "pass", "reason": "ok"}) + "\n",
        encoding="utf-8",
    )
    assert doctor.check_guard_metrics(log_path=clean, window_days=7) is True
    out = capsys.readouterr().out
    assert out.startswith("OK  guard-metrics")
    assert "0 fail-open" in out

    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps({"ts": now_iso, "guard": "code_lookup_gate", "decision": "fail_open", "reason": "err"}) + "\n",
        encoding="utf-8",
    )
    assert doctor.check_guard_metrics(log_path=bad, window_days=7) is True
    out = capsys.readouterr().out
    assert out.startswith("WARN  guard-metrics")
    assert "code_lookup_gate" in out
    assert "1 fail-open event(s)" in out
