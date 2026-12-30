"""Host-independent tests for T-1001 (WO-0073) and NOTE-2026-10-05.

Covers:
1. call_agy_print TIMEOUT message enrichment from cached quota_probe.json
   (exhausted, unreachable, ok, stale, missing, corrupt) without calling agy
   or reading the real vault.
2. worker_delegate / _worker_delegate_inner writing ledger rows on TIMEOUT,
   TIMEOUT_QUOTA, and input-size / file-cap REJECTED before raising.
3. scorecard.py keeping TIMEOUT, TIMEOUT_QUOTA, and REJECTED distinct from
   model verify failures (FAIL) and surfacing timeout counts visibly.
"""
import io
import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import delegate as d
import scorecard as sc


class _HangingPopen:
    def __init__(self, *args, **kwargs):
        self._killed = threading.Event()
        self.returncode = -9
        self.stderr = io.StringIO("")
        self.stdout = self._stdout_iter()

    def _stdout_iter(self):
        self._killed.wait(timeout=2)
        return
        yield  # pragma: no cover

    def poll(self):
        return None if not self._killed.is_set() else self.returncode

    def kill(self):
        self._killed.set()

    def wait(self, timeout=None):
        self._killed.wait(timeout=timeout)
        return self.returncode


def _write_probe_cache(path: Path, probed_at: datetime, ladder: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "probed_at": probed_at.isoformat(),
        "ladder": ladder,
    }), encoding="utf-8")
    return path


def _setup_worker_env(monkeypatch, tmp_path: Path):
    audit = tmp_path / "audit.log"
    monkeypatch.setattr(d, "AUDIT", audit)
    monkeypatch.setattr(d, "project_info", lambda: ("test-proj", "deadbeef"))
    monkeypatch.setattr(d, "check_budget", lambda *a, **k: None)
    monkeypatch.setattr(d, "is_channel_enabled", lambda ch: True)
    monkeypatch.setattr(d, "load_delegation_policy", lambda: {
        "probe_cache_ttl_s": 300,
        "worker_ladder": [],
        "never_auto": [],
    })
    monkeypatch.setattr(d, "_check_quota_before_dispatch", lambda *a, **k: None)
    return audit


# ---- 1. call_agy_print TIMEOUT enrichment ----------------------------------


def test_timeout_enriched_when_cached_probe_exhausted(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    ts = now.isoformat()
    cache = _write_probe_cache(
        tmp_path / "quota_probe.json",
        now,
        [{"channel": "agy", "model": "gemini-3.1-pro-high", "status": "exhausted"}],
    )
    monkeypatch.setattr(d, "load_delegation_policy", lambda: {"probe_cache_ttl_s": 300})
    monkeypatch.setattr(d.subprocess, "Popen", _HangingPopen)

    with pytest.raises(d.ProviderError) as exc_info:
        d.call_agy_print(
            "task", "gemini-3.1-pro-high", tmp_path,
            timeout_s=0.05, quota_cache_path=cache,
        )

    err = exc_info.value
    assert err.status == "TIMEOUT"
    assert err.quota_annotated is True
    msg = str(err)
    assert "likely QUOTA" in msg
    assert ts in msg
    assert "agy/gemini-3.1-pro-high" in msg
    assert "exhausted" in msg
    assert "print mode exceeded 0.05s" in msg


def test_timeout_enriched_when_cached_probe_unreachable(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    ts = now.isoformat()
    cache = _write_probe_cache(
        tmp_path / "quota_probe.json",
        now,
        [{"channel": "agy", "model": "gemini-3.1-pro-high", "status": "unreachable"}],
    )
    monkeypatch.setattr(d, "load_delegation_policy", lambda: {"probe_cache_ttl_s": 300})
    monkeypatch.setattr(d.subprocess, "Popen", _HangingPopen)

    with pytest.raises(d.ProviderError) as exc_info:
        d.call_agy_print(
            "task", "gemini-3.1-pro-high", tmp_path,
            timeout_s=0.05, quota_cache_path=cache,
        )

    err = exc_info.value
    assert err.status == "TIMEOUT"
    assert err.quota_annotated is True
    msg = str(err)
    assert "likely QUOTA" in msg
    assert ts in msg
    assert "agy/gemini-3.1-pro-high" in msg
    assert "unreachable" in msg


def test_timeout_cause_unknown_when_cached_probe_ok(monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    cache = _write_probe_cache(
        tmp_path / "quota_probe.json",
        now,
        [{"channel": "agy", "model": "gemini-3.1-pro-high", "status": "ok"}],
    )
    monkeypatch.setattr(d, "load_delegation_policy", lambda: {"probe_cache_ttl_s": 300})
    monkeypatch.setattr(d.subprocess, "Popen", _HangingPopen)

    with pytest.raises(d.ProviderError) as exc_info:
        d.call_agy_print(
            "task", "gemini-3.1-pro-high", tmp_path,
            timeout_s=0.05, quota_cache_path=cache,
        )

    err = exc_info.value
    assert err.status == "TIMEOUT"
    assert err.quota_annotated is False
    msg = str(err)
    assert "cause unknown" in msg
    assert "--quota" in msg
    assert "print mode exceeded 0.05s" in msg


def test_timeout_cause_unknown_when_cached_probe_stale(monkeypatch, tmp_path):
    stale_ts = datetime.now(timezone.utc) - timedelta(seconds=600)
    cache = _write_probe_cache(
        tmp_path / "quota_probe.json",
        stale_ts,
        [{"channel": "agy", "model": "gemini-3.1-pro-high", "status": "exhausted"}],
    )
    monkeypatch.setattr(d, "load_delegation_policy", lambda: {"probe_cache_ttl_s": 300})
    monkeypatch.setattr(d.subprocess, "Popen", _HangingPopen)

    with pytest.raises(d.ProviderError) as exc_info:
        d.call_agy_print(
            "task", "gemini-3.1-pro-high", tmp_path,
            timeout_s=0.05, quota_cache_path=cache,
        )

    err = exc_info.value
    assert err.status == "TIMEOUT"
    assert err.quota_annotated is False
    assert "cause unknown" in str(err)
    assert "--quota" in str(err)


def test_timeout_fails_open_when_cache_missing(monkeypatch, tmp_path):
    missing_cache = tmp_path / "does_not_exist" / "quota_probe.json"
    monkeypatch.setattr(d.subprocess, "Popen", _HangingPopen)

    with pytest.raises(d.ProviderError) as exc_info:
        d.call_agy_print(
            "task", "gemini-3.1-pro-high", tmp_path,
            timeout_s=0.05, quota_cache_path=missing_cache,
        )

    err = exc_info.value
    assert err.status == "TIMEOUT"
    assert err.quota_annotated is False
    assert err.short_reason == "print mode exceeded 0.05s"


def test_timeout_fails_open_when_cache_corrupt(monkeypatch, tmp_path):
    corrupt_cache = tmp_path / "quota_probe.json"
    corrupt_cache.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(d.subprocess, "Popen", _HangingPopen)

    with pytest.raises(d.ProviderError) as exc_info:
        d.call_agy_print(
            "task", "gemini-3.1-pro-high", tmp_path,
            timeout_s=0.05, quota_cache_path=corrupt_cache,
        )

    err = exc_info.value
    assert err.status == "TIMEOUT"
    assert err.quota_annotated is False
    assert err.short_reason == "print mode exceeded 0.05s"


# ---- 2. Ledger rows on TIMEOUT / TIMEOUT_QUOTA / REJECTED ------------------


@pytest.mark.parametrize("quota_annotated,expected_status", [
    (False, "TIMEOUT"),
    (True, "TIMEOUT_QUOTA"),
])
def test_worker_delegate_timeout_writes_ledger_row(
    monkeypatch, tmp_path, quota_annotated, expected_status
):
    audit = _setup_worker_env(monkeypatch, tmp_path)
    target = tmp_path / "hello.py"
    target.write_text("x = 1\n", encoding="utf-8")

    def _timeout_caller(*args, **kwargs):
        raise d.ProviderError(
            "agy", "TIMEOUT",
            "TIMEOUT (likely QUOTA): print mode exceeded 600s"
            if quota_annotated else "print mode exceeded 600s",
            quota_annotated=quota_annotated,
        )

    monkeypatch.setattr(d, "call_agy_print", _timeout_caller)

    with pytest.raises(ValueError, match="unavailable"):
        d.worker_delegate(
            task="edit hello.py",
            model="gemini-3.1-pro-high",
            files_arg="hello.py",
            allow_write_arg="hello.py",
            verify_cmd="true",
            retries=0,
            project_root=tmp_path,
            resume=False,
        )

    assert audit.exists()
    rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    rec = rows[0]
    assert rec["verify_status"] == expected_status
    assert rec["verify_present"] is False
    assert isinstance(rec["latency_s"], (int, float))
    assert rec["latency_s"] >= 0
    assert rec["files_written"] == []
    assert rec["channel"] == d.get_model_channel("gemini-3.1-pro-high")
    assert rec["quota_channel"] == d.MODELS["gemini-3.1-pro-high"]["quota_channel"]
    assert "error_reason" in rec and "TIMEOUT" in rec["error_reason"]


def test_worker_delegate_input_size_rejection_writes_ledger_row(monkeypatch, tmp_path):
    audit = _setup_worker_env(monkeypatch, tmp_path)
    big = tmp_path / "big.py"
    big.write_text("a = 1\n" * 500, encoding="utf-8")

    with pytest.raises(ValueError, match="over the cap"):
        d.worker_delegate(
            task="edit big.py",
            model="gemini-3.1-pro-high",
            files_arg="big.py",
            allow_write_arg="big.py",
            verify_cmd="true",
            retries=0,
            project_root=tmp_path,
            max_input_bytes=100,
        )

    assert audit.exists()
    rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    rec = rows[0]
    assert rec["verify_status"] == "REJECTED"
    assert rec["verify_present"] is False
    assert rec["files_written"] == []
    assert isinstance(rec["latency_s"], (int, float))
    assert rec["latency_s"] >= 0
    assert rec["model_asked"] == "gemini-3.1-pro-high"
    assert rec["quota_channel"] == d.MODELS["gemini-3.1-pro-high"]["quota_channel"]
    assert "over the cap" in rec["error_reason"]


def test_worker_delegate_file_cap_rejection_writes_ledger_row(monkeypatch, tmp_path):
    audit = _setup_worker_env(monkeypatch, tmp_path)
    for i in range(3):
        (tmp_path / f"f{i}.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="over the cap of 2"):
        d.worker_delegate(
            task="edit files",
            model="gemini-3.1-pro-high",
            files_arg="f0.py,f1.py,f2.py",
            allow_write_arg="*.py",
            verify_cmd="true",
            retries=0,
            project_root=tmp_path,
            max_files=2,
        )

    rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    rec = rows[0]
    assert rec["verify_status"] == "REJECTED"
    assert rec["verify_present"] is False
    assert rec["files_written"] == []
    assert isinstance(rec["latency_s"], (int, float))
    assert "3 files requested" in rec["error_reason"]


# ---- 3. Scorecard separation -----------------------------------------------


def test_scorecard_excludes_timeouts_and_rejections_from_verify_pass(tmp_path):
    audit_file = tmp_path / "audit.log"
    records = [
        {"mode": "worker", "model_asked": "gemini-flash", "verify_status": "PASS", "verify_present": True},
        {"mode": "worker", "model_asked": "gemini-flash", "verify_status": "FAIL", "verify_present": True},
        {"mode": "worker", "model_asked": "gemini-flash", "verify_status": "TIMEOUT", "verify_present": False},
        {"mode": "worker", "model_asked": "gemini-flash", "verify_status": "TIMEOUT_QUOTA", "verify_present": False},
        {"mode": "worker", "model_asked": "gemini-flash", "verify_status": "REJECTED", "verify_present": False},
    ]
    audit_file.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    out = sc.show_scorecard(audit_file)
    lines = out.splitlines()
    headers = [c.strip() for c in lines[0].split("  ") if c.strip()]
    row = [c.strip() for c in lines[2].split("  ") if c.strip()]

    assert row[headers.index("model")] == "gemini-flash"
    assert row[headers.index("verify_pass")] == "50.0%"
    assert row[headers.index("%unverified")] == "0.0%"
    assert row[headers.index("timeouts")] == "2 (quota:1)"
    assert "Timeouts (excluded from verify_pass): 2 (quota-annotated: 1)" in out
    assert "Rejected pre-dispatch (excluded from verify_pass): 1" in out
