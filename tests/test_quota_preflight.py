"""Tests for quota preflight probing and real-dispatch quota handling (T-1000)."""
import json
import subprocess
from datetime import datetime, timezone
import pytest

import delegate as d


def test_probe_channel_ok(monkeypatch):
    monkeypatch.setattr(d, "_cli_bin", lambda name: f"/mock/bin/{name}")

    def mock_run(cmd, capture_output, text, timeout):
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(subprocess, "run", mock_run)

    res = d._probe_channel("agy", "gemini-flash", timeout_s=5)
    assert res["status"] == "ok"
    assert res["channel"] == "agy"
    assert res["model"] == "gemini-flash"


def test_probe_channel_exhausted_timeout(monkeypatch):
    monkeypatch.setattr(d, "_cli_bin", lambda name: f"/mock/bin/{name}")

    def mock_run(cmd, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", mock_run)

    res = d._probe_channel("agy", "gemini-flash", timeout_s=5)
    assert res["status"] == "exhausted"
    assert "exhausted (inferred from probe timeout — flash does not report quota)" in res["detail"]


def test_probe_channel_exhausted_provider_error(monkeypatch):
    monkeypatch.setattr(d, "_cli_bin", lambda name: f"/mock/bin/{name}")

    def mock_run(cmd, capture_output, text, timeout):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Quota exceeded. Resets in 2h21m40s")

    monkeypatch.setattr(subprocess, "run", mock_run)

    res = d._probe_channel("agy", "gemini-flash", timeout_s=5)
    assert res["status"] == "exhausted"
    assert res["resets_in"] == "2h21m40s"


def test_probe_channel_unreachable_init_error(monkeypatch):
    monkeypatch.setattr(d, "_cli_bin", lambda name: f"/mock/bin/{name}")

    def mock_run(cmd, capture_output, text, timeout):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP -9: connection refused")

    monkeypatch.setattr(subprocess, "run", mock_run)

    res = d._probe_channel("agy", "gemini-flash", timeout_s=5)
    assert res["status"] == "unreachable"
    assert "HTTP -9" in res["detail"]


def test_probe_channel_unknown_missing_binary(monkeypatch):
    monkeypatch.setattr(d, "_cli_bin", lambda name: None)

    res = d._probe_channel("agy", "gemini-flash", timeout_s=5)
    assert res["status"] == "unknown"
    assert "missing binary" in res["detail"]


def test_show_quota_exit_0_when_any_ok(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    # show_quota resolves an agy rung's alias to its served model id before probing
    # (so the real agy CLI gets a model it recognizes) — keep this test's alias-level
    # assertions deterministic by making resolution a no-op here.
    monkeypatch.setattr(d, "resolve_model", lambda name: name)

    def mock_probe(ch, mod, timeout):
        if mod == "gemini-flash":
            return {"channel": ch, "model": mod, "status": "ok", "detail": "ok", "resets_in": None}
        return {"channel": ch, "model": mod, "status": "exhausted", "detail": "timeout", "resets_in": None}

    monkeypatch.setattr(d, "_probe_channel", mock_probe)

    with pytest.raises(SystemExit) as exc:
        d.show_quota(fresh=True, as_json=False)
    assert exc.value.code == 0

    out = capsys.readouterr().out
    assert "[agy/gemini-flash] ok" in out
    assert "Router-side headroom (router-side accounting, not provider quota)" in out


def test_show_quota_exit_3_when_all_down(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))

    def mock_probe(ch, mod, timeout):
        return {"channel": ch, "model": mod, "status": "exhausted", "detail": "rate limit", "resets_in": "22h"}

    monkeypatch.setattr(d, "_probe_channel", mock_probe)

    with pytest.raises(SystemExit) as exc:
        d.show_quota(fresh=True, as_json=False)
    assert exc.value.code == 3


def test_show_quota_json_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))

    def mock_probe(ch, mod, timeout):
        return {"channel": ch, "model": mod, "status": "ok", "detail": "ok", "resets_in": None}

    monkeypatch.setattr(d, "_probe_channel", mock_probe)

    with pytest.raises(SystemExit) as exc:
        d.show_quota(fresh=True, as_json=True)
    assert exc.value.code == 0

    out = capsys.readouterr().out
    data = json.loads(out)
    assert "ladder" in data
    assert "router_side_note" in data
    assert data["router_side_note"] == "router-side accounting, not provider quota"


def test_show_quota_cache_reuse_and_fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    calls = []

    def mock_probe(ch, mod, timeout):
        calls.append((ch, mod))
        return {"channel": ch, "model": mod, "status": "ok", "detail": "ok", "resets_in": None}

    monkeypatch.setattr(d, "_probe_channel", mock_probe)

    # First call probes
    with pytest.raises(SystemExit):
        d.show_quota(fresh=False, as_json=False)
    assert len(calls) == 3

    # Second call uses cache (no new probe calls)
    with pytest.raises(SystemExit):
        d.show_quota(fresh=False, as_json=False)
    assert len(calls) == 3

    # Third call with fresh=True re-probes
    with pytest.raises(SystemExit):
        d.show_quota(fresh=True, as_json=False)
    assert len(calls) == 6


def test_real_dispatch_exhaustion_invalidates_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    cache_path = tmp_path / "data" / "quota_probe.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps({
        "probed_at": datetime.now(timezone.utc).isoformat(),
        "ladder": [
            {"channel": "agy", "model": "gemini-flash", "status": "ok", "detail": "ok", "resets_in": None}
        ],
        "router_side_note": "router-side accounting, not provider quota",
    }))

    # Cached check passes
    d._check_quota_before_dispatch("agy", "gemini-flash")

    # Real call fails with quota error -> invalidates cache
    d._record_channel_quota_exhausted("agy", "gemini-flash", resets_in="22h")

    # Now cache has exhausted status and raises QUOTA_EXHAUSTED
    with pytest.raises(d.QuotaExhaustedError) as exc_info:
        d._check_quota_before_dispatch("agy", "gemini-flash")
    msg = str(exc_info.value)
    assert "QUOTA_EXHAUSTED: agy/gemini-flash, resets in ~22h" in msg
    assert "shared agy pool — do not retry in a loop" in msg


def test_router_side_headroom(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    budgets_file = data_dir / "budgets.json"
    budgets_file.write_text(json.dumps({
        "daily_token_budget": {
            "google-ai-pro-gemini": 150000000
        }
    }))

    audit_file = data_dir / "audit.log"
    now_iso = datetime.now().astimezone().isoformat()
    audit_file.write_text(json.dumps({
        "ts": now_iso,
        "quota_channel": "google-ai-pro-gemini",
        "in": 1000000,
        "out": 500000,
        "cache": 0,
        "cached": False,
    }) + "\n")

    headroom = d._compute_router_side_headroom()
    stats = headroom["google-ai-pro-gemini"]
    assert stats["budget"] == 150000000
    assert stats["spent"] == 1500000
    assert stats["headroom"] == 148500000


def test_delegate_inner_fails_fast_on_cached_agy_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(d, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(d, "BUDGETS", tmp_path / "data" / "budgets.json")
    monkeypatch.setattr(d, "AUDIT", tmp_path / "data" / "audit.log")
    monkeypatch.setattr(d, "CACHE", tmp_path / "data" / "cache.json")

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "quota_probe.json").write_text(json.dumps({
        "probed_at": datetime.now(timezone.utc).isoformat(),
        "ladder": [
            {
                "channel": "agy",
                "model": "gemini-3.8-flash-high",
                "status": "exhausted",
                "resets_in": "22h",
            }
        ],
    }))

    monkeypatch.setattr(d, "resolve_model", lambda name: "gemini-3.8-flash-high")
    monkeypatch.setitem(d.MODELS, "gemini-3.8-flash-high", {
        "api": "gemini-3.8-flash-high",
        "provider": "agy_cli",
        "url": "local://agy",
        "key": "",
        "cin": 0.0,
        "cout": 0.0,
        "ccache": 0.0,
    })

    with pytest.raises(d.QuotaExhaustedError) as exc:
        d._delegate_inner("hello", "gemini-3.8-flash-high", use_cache=False)
    assert "QUOTA_EXHAUSTED: agy/gemini-3.8-flash-high, resets in ~22h" in str(exc.value)
