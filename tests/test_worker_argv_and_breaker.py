"""Host-independent tests for WO-0076 (T-1004) and WO-0077 (T-1005).

Covers:
- T-1004: overridden max_input_bytes validated against OS argv capacity
  (os.sysconf("SC_ARG_MAX") with conservative fallback when unavailable).
- T-1005: max_tokens_per_run=0 requires a non-empty written reason, records it
  in the worker audit ledger, exposes it in the MCP delegate_worker schema, and
  surfaces usage counts in scorecard.py.
"""
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "mcp"))

import delegate as d  # noqa: E402
import scorecard as sc  # noqa: E402
import server as mcp_server  # noqa: E402


def _make_files(tmp_path: Path, spec: dict[str, int]) -> str:
    for name, size in spec.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"a" * size)
    return ",".join(spec)


# ---------------------------------------------------------------------------
# T-1004: OS argv capacity guard on overridden max_input_bytes
# ---------------------------------------------------------------------------

def test_override_within_mocked_arg_max_is_accepted(tmp_path, monkeypatch):
    files = _make_files(tmp_path, {"mod.py": 450_000})
    monkeypatch.setattr(os, "sysconf", lambda name: 1_048_576 if name == "SC_ARG_MAX" else 0)
    monkeypatch.setattr(d, "_env_bytes", lambda: 4_096)
    d._enforce_verify_and_cap(
        files,
        "mod.py",
        "pytest -q",
        None,
        None,
        project_root=tmp_path,
        max_input_bytes=600_000,
        task_text="small task",
    )


def test_override_exceeding_mocked_arg_max_raises_actionable_value_error(tmp_path, monkeypatch):
    files = _make_files(tmp_path, {"uv.lock": 500_000, "CHANGELOG.md": 150_000})
    monkeypatch.setattr(os, "sysconf", lambda name: 512_000 if name == "SC_ARG_MAX" else 0)
    monkeypatch.setattr(d, "_env_bytes", lambda: 4_096)
    with pytest.raises(ValueError) as exc_info:
        d._enforce_verify_and_cap(
            files,
            "uv.lock,CHANGELOG.md",
            "pytest -q",
            None,
            None,
            project_root=tmp_path,
            max_input_bytes=1_000_000,
            task_text="update deps",
        )
    msg = str(exc_info.value)
    assert "T-1004" in msg
    assert "SC_ARG_MAX" in msg
    assert "uv.lock" in msg
    assert "CHANGELOG.md" in msg
    assert "KB" in msg


def test_zero_max_input_bytes_still_checked_against_arg_max(tmp_path, monkeypatch):
    files = _make_files(tmp_path, {"huge.lock": 600_000})
    monkeypatch.setattr(os, "sysconf", lambda name: 512_000 if name == "SC_ARG_MAX" else 0)
    monkeypatch.setattr(d, "_env_bytes", lambda: 4_096)
    with pytest.raises(ValueError, match="T-1004"):
        d._enforce_verify_and_cap(
            files,
            "huge.lock",
            "pytest -q",
            None,
            None,
            project_root=tmp_path,
            max_input_bytes=0,
        )


@pytest.mark.parametrize("exc_cls", [AttributeError, ValueError, OSError])
def test_sc_arg_max_unavailable_uses_conservative_fallback(tmp_path, monkeypatch, exc_cls):
    def boom(_name):
        raise exc_cls("no SC_ARG_MAX")

    monkeypatch.setattr(os, "sysconf", boom)
    monkeypatch.setattr(d, "_env_bytes", lambda: 1_024)
    assert d._get_argv_capacity_bytes() == d.DEFAULT_ARGV_CAPACITY_BYTES

    files = _make_files(tmp_path, {"too_big.py": d.DEFAULT_ARGV_CAPACITY_BYTES + 10_000})
    with pytest.raises(ValueError, match="too_big.py"):
        d._enforce_verify_and_cap(
            files,
            "too_big.py",
            "pytest -q",
            None,
            None,
            project_root=tmp_path,
            max_input_bytes=500_000,
        )


# ---------------------------------------------------------------------------
# T-1005: max_tokens_per_run=0 requires explicit written reason + audit
# ---------------------------------------------------------------------------

def _patch_test_model(tmp_path, monkeypatch):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setattr(d, "MODELS", {
        "test-gemini": {
            "provider": "gemini",
            "api": "gemini-test",
            "key": "GEMINI_API_KEY",
            "cin": 0.0,
            "cout": 0.0,
            "quota_channel": "google-ai-pro-gemini",
        }
    })
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setattr(d, "is_channel_enabled", lambda _ch: True)
    monkeypatch.setattr(d, "load_delegation_policy", lambda: {"worker_ladder": [], "never_auto": []})
    monkeypatch.setattr(d, "check_budget", lambda *_a, **_kw: None)
    monkeypatch.setattr(d, "_check_quota_before_dispatch", lambda *_a, **_kw: None)
    monkeypatch.setattr(d, "project_info", lambda: ("test-proj", "abc1234"))
    monkeypatch.setattr(
        d,
        "call_gemini",
        lambda *_a, **_kw: (
            "===FILE: docs/note.md===\nhi\n===END FILE===\n===SUMMARY===\nok\n===END SUMMARY===\n",
            "gemini-test",
            "req-1",
            100,
            50,
            0,
            0,
        ),
    )


def test_zero_token_budget_without_reason_is_refused(tmp_path):
    with pytest.raises(ValueError) as exc_info:
        d._enforce_verify_and_cap(
            "docs/note.md",
            "docs/**",
            "",
            None,
            None,
            project_root=tmp_path,
            max_tokens_per_run=0,
            unlimited_tokens_reason=None,
        )
    msg = str(exc_info.value)
    assert "silent overspend is forbidden even by omission" in msg
    assert "unlimited_tokens_reason" in msg


@pytest.mark.parametrize("bad_reason", ["", "   ", "\t\n"])
def test_zero_token_budget_with_whitespace_reason_is_refused(tmp_path, bad_reason):
    with pytest.raises(ValueError, match="empty/whitespace"):
        d._enforce_verify_and_cap(
            "docs/note.md",
            "docs/**",
            "",
            None,
            None,
            project_root=tmp_path,
            max_tokens_per_run=0,
            unlimited_tokens_reason=bad_reason,
        )


def test_zero_token_budget_with_reason_accepted_and_audited(tmp_path, monkeypatch):
    _patch_test_model(tmp_path, monkeypatch)
    reason = "one-shot large migration approved by owner"
    d.worker_delegate(
        "update note",
        "test-gemini",
        files_arg="docs/note.md",
        allow_write_arg="docs/**",
        verify_cmd="",
        retries=0,
        project_root=tmp_path,
        max_tokens_per_run=0,
        unlimited_tokens_reason=reason,
    )
    recs = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines() if line.strip()]
    assert len(recs) == 1
    assert recs[0]["max_tokens_per_run"] == 0
    assert recs[0]["unlimited_tokens_reason"] == reason


@pytest.mark.parametrize("budget", [None, 8_000_000, 250_000])
def test_positive_or_default_token_budget_requires_no_reason(tmp_path, monkeypatch, budget):
    _patch_test_model(tmp_path, monkeypatch)
    d.worker_delegate(
        "update note",
        "test-gemini",
        files_arg="docs/note.md",
        allow_write_arg="docs/**",
        verify_cmd="",
        retries=0,
        project_root=tmp_path,
        max_tokens_per_run=budget,
    )
    recs = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines() if line.strip()]
    assert len(recs) == 1
    assert recs[0]["unlimited_tokens_reason"] is None
    assert recs[0]["max_tokens_per_run"] == (budget if budget is not None else d.DEFAULT_MAX_TOKENS_PER_RUN)


# ---------------------------------------------------------------------------
# T-1005: MCP schema/handler wiring and scorecard visibility
# ---------------------------------------------------------------------------

def test_mcp_delegate_worker_schema_and_handler_wire_unlimited_tokens_reason(tmp_path, monkeypatch):
    tool = next(t for t in mcp_server.TOOLS if t["name"] == "delegate_worker")
    props = tool["inputSchema"]["properties"]
    assert "unlimited_tokens_reason" in props
    assert "unlimited_tokens_reason" in props["max_tokens_per_run"]["description"]

    captured = {}

    def fake_worker_delegate(*_args, **kwargs):
        captured.update(kwargs)
        return "ok"

    monkeypatch.setattr(mcp_server.d, "resolve_model", lambda m: m)
    monkeypatch.setattr(mcp_server.d, "worker_delegate", fake_worker_delegate)

    mcp_server.handle_delegate_worker({
        "prompt": "do work",
        "workdir": str(tmp_path),
        "max_tokens_per_run": 0,
        "unlimited_tokens_reason": "owner approved unbounded run",
    })
    assert captured["max_tokens_per_run"] == 0
    assert captured["unlimited_tokens_reason"] == "owner approved unbounded run"


def test_scorecard_surfaces_unlimited_token_breaker_counts(tmp_path):
    audit = tmp_path / "audit.log"
    records = [
        {"ts": "2026-12-30T01:00:00+00:00", "model_asked": "model-a", "mode": "worker", "max_tokens_per_run": 0, "unlimited_tokens_reason": "approved"},
        {"ts": "2026-12-30T01:05:00+00:00", "model_asked": "model-a", "mode": "worker", "max_tokens_per_run": 0, "unlimited_tokens_reason": "retry"},
        {"ts": "2026-12-30T01:10:00+00:00", "model_asked": "model-b", "mode": "worker", "max_tokens_per_run": 8_000_000, "unlimited_tokens_reason": None},
        {"ts": "2026-12-30T01:15:00+00:00", "model_asked": "model-b", "mode": "worker", "max_tokens_per_run": 0, "unlimited_tokens_reason": "migration"},
    ]
    audit.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    out = sc.show_scorecard(audit)
    assert "Unlimited token breaker (max_tokens_per_run=0): 3 run(s)" in out
    assert "model-a=2" in out
    assert "model-b=1" in out
