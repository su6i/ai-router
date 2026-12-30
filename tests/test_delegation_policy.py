"""Tests for delegation policy and model resolution (T-1000)."""
import json
import os
from datetime import datetime, timezone
import pytest

import delegate as d


def test_default_delegation_policy_created_when_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    policy_file = tmp_path / "data" / "delegation_policy.json"
    assert not policy_file.exists()

    policy = d.load_delegation_policy()
    assert policy_file.exists()
    assert policy["enforce_layer2"] is True
    assert policy["layer2_model"] == "sonnet"
    assert policy["allow_architect_as_reviewer_when_l1_exhausted"] is True
    assert len(policy["worker_ladder"]) == 3
    assert policy["worker_ladder"][0]["channel"] == "agy"
    assert policy["worker_ladder"][0]["model"] == "gemini-flash"
    assert policy["worker_ladder"][0]["cost"] == "free"
    assert policy["never_auto"] == ["deepseek-*", "minimax*"]
    assert policy["probe_timeout_s"] == 25
    assert policy["probe_cache_ttl_s"] == 300


def test_delegation_policy_custom_layer2_model(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    custom_policy = {
        "enforce_layer2": True,
        "layer2_model": "minimax",
        "allow_architect_as_reviewer_when_l1_exhausted": False,
        "worker_ladder": [
            {"channel": "agy", "model": "gemini-flash", "cost": "free"}
        ],
        "never_auto": ["deepseek-*"],
        "probe_timeout_s": 15,
        "probe_cache_ttl_s": 120,
    }
    (data_dir / "delegation_policy.json").write_text(json.dumps(custom_policy, indent=2))

    loaded = d.load_delegation_policy()
    assert loaded["layer2_model"] == "minimax"
    assert loaded["allow_architect_as_reviewer_when_l1_exhausted"] is False
    assert loaded["probe_timeout_s"] == 15
    assert loaded["probe_cache_ttl_s"] == 120


def test_malformed_delegation_policy_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "delegation_policy.json").write_text("{corrupted-json: [")

    loaded = d.load_delegation_policy()
    assert loaded["layer2_model"] == "sonnet"
    assert loaded["probe_timeout_s"] == 25


def test_resolve_model_paid_alias_refusal():
    # Bare aliases to paid models must raise PAID_MODEL_REFUSED
    with pytest.raises(ValueError) as exc_ds:
        d.resolve_model("ds")
    assert "PAID_MODEL_REFUSED: alias 'ds' resolves to paid 'flash'; pass the id explicitly" in str(exc_ds.value)

    with pytest.raises(ValueError) as exc_m3:
        d.resolve_model("m3")
    assert "PAID_MODEL_REFUSED: alias 'm3' resolves to paid 'minimax'; pass the id explicitly" in str(exc_m3.value)

    with pytest.raises(ValueError) as exc_reasoner:
        d.resolve_model("reasoner")
    assert "PAID_MODEL_REFUSED: alias 'reasoner' resolves to paid 'pro'; pass the id explicitly" in str(exc_reasoner.value)

    with pytest.raises(ValueError) as exc_grok4:
        d.resolve_model("grok4")
    assert "PAID_MODEL_REFUSED: alias 'grok4' resolves to paid 'grok'; pass the id explicitly" in str(exc_grok4.value)

    # Explicit paid model IDs resolve fine
    assert d.resolve_model("flash") == "flash"
    assert d.resolve_model("pro") == "pro"
    assert d.resolve_model("minimax") == "minimax"
    assert d.resolve_model("grok") == "grok"
    assert d.resolve_model("grok-4.5") == "grok-4.5"


def test_dispatch_lock_mutual_exclusion(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    lock_file = tmp_path / "data" / "dispatch.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # Simulate an active process holding the lock
    lock_file.write_text(json.dumps({
        "pid": os.getpid(),
        "acquired_at": datetime.now(timezone.utc).isoformat(),
    }))

    # Second acquisition should fail / time out
    with pytest.raises(RuntimeError) as exc_info:
        with d.dispatch_lock("agy", cost="free", timeout_s=0.2, poll_interval=0.05):
            pass
    assert "DISPATCH_LOCKED:" in str(exc_info.value)


def test_dispatch_lock_stale_lock_broken(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    lock_file = tmp_path / "data" / "dispatch.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # Fake dead PID
    lock_file.write_text(json.dumps({
        "pid": 9999999,
        "acquired_at": datetime.now(timezone.utc).isoformat(),
    }))

    # Stale lock must be broken and acquisition succeeds
    with d.dispatch_lock("agy", cost="free", timeout_s=0.5, poll_interval=0.05):
        assert lock_file.exists()
        current_data = json.loads(lock_file.read_text())
        assert current_data["pid"] == os.getpid()

    # After exit, lock file is released
    assert not lock_file.exists()


def test_dispatch_lock_stale_by_age_broken(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    lock_file = tmp_path / "data" / "dispatch.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # Old acquired_at timestamp (>600s ago)
    lock_file.write_text(json.dumps({
        "pid": os.getpid(),
        "acquired_at": "2026-01-01T00:00:00+00:00",
    }))

    with d.dispatch_lock("agy", cost="free", timeout_s=0.5, poll_interval=0.05):
        assert lock_file.exists()
        current_data = json.loads(lock_file.read_text())
        assert current_data["pid"] == os.getpid()


def test_worker_audit_ledger_fields(tmp_path, monkeypatch):
    audit_file = tmp_path / "audit.log"
    monkeypatch.setattr(d, "AUDIT", audit_file)

    d._write_worker_audit(
        model="gemini-flash",
        echoed="gemini-3.8-flash-high",
        project="ai-router",
        commit="abcdef1",
        written=[("foo.py", 100)],
        rejected=[],
        verify_cmd="pytest",
        verify_status="PASS",
        attempts=1,
        cost=0.0,
        channel="agy",
        ladder_rung=1,
        fallback_reason="quota_exhausted: agy/gemini-flash",
    )

    assert audit_file.exists()
    line = audit_file.read_text().strip()
    rec = json.loads(line)
    assert rec["channel"] == "agy"
    assert rec["ladder_rung"] == 1
    assert rec["fallback_reason"] == "quota_exhausted: agy/gemini-flash"


def test_emit_ladder_hop_stderr_format(capsys):
    d._emit_ladder_hop(
        "agy", "gemini-flash", "22h", "agy", "claude-sonnet-4-6", "free", exhausted=True
    )
    err = capsys.readouterr().err
    assert "⚠️  agy/gemini-flash exhausted (resets ~22h) → falling back to agy/claude-sonnet-4-6" in err

    d._emit_ladder_hop(
        "agy", "claude-sonnet-4-6", None, "claude-cli", "sonnet", "claude-subscription", exhausted=False
    )
    err2 = capsys.readouterr().err
    assert "⚠️  agy/claude-sonnet-4-6 unavailable → falling back to claude-cli sonnet (CONSUMES CLAUDE QUOTA)" in err2


def test_env_gate_allows_explicit_and_unattended(monkeypatch):
    monkeypatch.setenv("AI_ROUTER_ALLOW_CLAUDE_FALLBACK", "1")
    assert d._env_gate_allows("AI_ROUTER_ALLOW_CLAUDE_FALLBACK") is True

    monkeypatch.setenv("AI_ROUTER_ALLOW_CLAUDE_FALLBACK", "0")
    assert d._env_gate_allows("AI_ROUTER_ALLOW_CLAUDE_FALLBACK") is False

    monkeypatch.delenv("AI_ROUTER_ALLOW_CLAUDE_FALLBACK", raising=False)
    monkeypatch.setenv("CI", "true")
    assert d._env_gate_allows("AI_ROUTER_ALLOW_CLAUDE_FALLBACK") is False

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr("sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})())
    assert d._env_gate_allows("AI_ROUTER_ALLOW_CLAUDE_FALLBACK") is True

    monkeypatch.setattr("sys.stdin", type("FakePipe", (), {"isatty": lambda self: False})())
    assert d._env_gate_allows("AI_ROUTER_ALLOW_CLAUDE_FALLBACK") is False
