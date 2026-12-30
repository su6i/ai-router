"""Host-independent tests for policy-driven hooks/layer_guard.py (T-1000 / D-252)."""
import importlib.util
import io
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "layer_guard.py"


def _load_hook():
    spec = importlib.util.spec_from_file_location("layer_guard_mod", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _run_hook(monkeypatch, capsys, tmp_path, payload, policy=None, probe_cache=None, env_layer2=None):
    mod = _load_hook()
    log_path = tmp_path / "logs" / "layer-guard.jsonl"
    monkeypatch.setattr(mod, "LOG_PATH", log_path)
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))

    if env_layer2 is None:
        monkeypatch.delenv("SU6I_LAYER2", raising=False)
    else:
        monkeypatch.setenv("SU6I_LAYER2", env_layer2)

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    if policy is not None:
        (data_dir / "delegation_policy.json").write_text(
            policy if isinstance(policy, str) else json.dumps(policy),
            encoding="utf-8",
        )
    if probe_cache is not None:
        (data_dir / "quota_probe.json").write_text(
            probe_cache if isinstance(probe_cache, str) else json.dumps(probe_cache),
            encoding="utf-8",
        )

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    mod.main()
    stdout = capsys.readouterr().out.strip()
    output = json.loads(stdout) if stdout else None
    logs = []
    if log_path.exists():
        logs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return output, logs


def _base_payload(tool="mcp__ai-router__delegate_worker", **extra):
    return {"tool_name": tool, "session_id": "sess-1", "cwd": "/tmp/repo", **extra}


def _default_policy(**overrides):
    pol = {
        "enforce_layer2": True,
        "layer2_model": "sonnet",
        "allow_architect_as_reviewer_when_l1_exhausted": True,
        "worker_ladder": [
            {"channel": "agy", "model": "gemini-flash", "cost": "free"},
            {"channel": "agy", "model": "claude-sonnet-4-6", "cost": "free"},
            {"channel": "claude-cli", "model": "sonnet", "cost": "claude-subscription"},
        ],
        "never_auto": ["deepseek-*", "minimax*"],
        "probe_timeout_s": 25,
        "probe_cache_ttl_s": 300,
    }
    pol.update(overrides)
    return pol


def test_enforce_layer2_false_allows_and_logs_snapshot(monkeypatch, capsys, tmp_path):
    pol = _default_policy(enforce_layer2=False, layer2_model="minimax")
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=pol)
    assert out is None
    assert len(logs) == 1
    assert logs[0]["decision"] == "allow"
    assert logs[0]["reason"] == "enforce_layer2=false"
    assert logs[0]["policy"]["enforce_layer2"] is False
    assert logs[0]["policy"]["layer2_model"] == "minimax"


def test_enforce_layer2_true_denies_and_honours_custom_layer2_model(monkeypatch, capsys, tmp_path):
    pol = _default_policy(enforce_layer2=True, layer2_model="minimax")
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=pol)
    assert out is not None
    hook_out = out["hookSpecificOutput"]
    assert hook_out["permissionDecision"] == "deny"
    assert "minimax" in hook_out["permissionDecisionReason"]
    assert "sonnet" not in hook_out["permissionDecisionReason"]
    assert logs[0]["decision"] == "deny"
    assert logs[0]["policy"]["layer2_model"] == "minimax"


def test_layer2_env_exempt_passes_through(monkeypatch, capsys, tmp_path):
    pol = _default_policy(enforce_layer2=True)
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=pol, env_layer2="1")
    assert out is None
    assert logs[0]["decision"] == "allow"
    assert logs[0]["env_layer2"] is True
    assert logs[0]["policy"]["enforce_layer2"] is True


def test_l1_exhausted_allows_with_warning_and_evidence(monkeypatch, capsys, tmp_path):
    now_iso = datetime.now(timezone.utc).isoformat()
    pol = _default_policy(enforce_layer2=True, allow_architect_as_reviewer_when_l1_exhausted=True)
    cache = {
        "probed_at": now_iso,
        "ladder": [
            {"channel": "agy", "model": "gemini-flash", "status": "exhausted", "resets_in": "22h"},
            {"channel": "agy", "model": "claude-sonnet-4-6", "status": "unreachable", "resets_in": None},
        ],
    }
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=pol, probe_cache=cache)
    assert out is not None
    hook_out = out["hookSpecificOutput"]
    assert hook_out["permissionDecision"] == "allow"
    reason = hook_out["permissionDecisionReason"]
    assert "D-252 PERMIT WITH WARNING" in reason
    assert "agy/gemini-flash=exhausted" in reason
    assert "22h" in reason
    assert "agy/claude-sonnet-4-6=unreachable" in reason
    assert now_iso in reason
    assert logs[0]["decision"] == "allow_l1_exhausted"
    assert logs[0]["evidence"]["probed_at"] == now_iso


def test_l1_partially_ok_still_denies(monkeypatch, capsys, tmp_path):
    now_iso = datetime.now(timezone.utc).isoformat()
    pol = _default_policy(enforce_layer2=True, allow_architect_as_reviewer_when_l1_exhausted=True)
    cache = {
        "probed_at": now_iso,
        "ladder": [
            {"channel": "agy", "model": "gemini-flash", "status": "exhausted", "resets_in": "22h"},
            {"channel": "agy", "model": "claude-sonnet-4-6", "status": "ok", "resets_in": None},
        ],
    }
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=pol, probe_cache=cache)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert logs[0]["decision"] == "deny"


def test_l1_exhausted_denied_when_flag_false(monkeypatch, capsys, tmp_path):
    now_iso = datetime.now(timezone.utc).isoformat()
    pol = _default_policy(enforce_layer2=True, allow_architect_as_reviewer_when_l1_exhausted=False)
    cache = {
        "probed_at": now_iso,
        "ladder": [
            {"channel": "agy", "model": "gemini-flash", "status": "exhausted", "resets_in": "22h"},
            {"channel": "agy", "model": "claude-sonnet-4-6", "status": "exhausted", "resets_in": "22h"},
        ],
    }
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=pol, probe_cache=cache)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert logs[0]["decision"] == "deny"


@pytest.mark.parametrize("bad_policy", ["{not-json", "[]"])
def test_malformed_policy_falls_back_to_safe_default(monkeypatch, capsys, tmp_path, bad_policy):
    out, logs = _run_hook(monkeypatch, capsys, tmp_path, _base_payload(), policy=bad_policy)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert logs[0]["policy"]["enforce_layer2"] is True
