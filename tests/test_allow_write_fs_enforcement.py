"""Tests for filesystem-level --allow-write enforcement (NOTE-2026-09-13).

Verifies that delegate_worker snapshots non-allowed files before invoking the
worker runner, detects created/modified/deleted files outside --allow-write
(even if the runner raises), restores exact pre-run bytes (or unlinks newly
created files and empty dirs), fails verification loudly as
WROTE_OUTSIDE_ALLOW_LIST, reports truthful summaries, records scope_violations
in the ledger, and surfaces them in scorecard.py.

Host-independent: all files and ledgers live in tmp_path, no network or live CLI.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import delegate as d
import scorecard as sc


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(d, "CACHE", tmp_path / "cache.db")
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setattr(d, "SESSIONS", tmp_path / "sessions")
    monkeypatch.setattr(d, "WORKER_SESSIONS", tmp_path / "worker_sessions.json")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-tests")
    monkeypatch.setitem(d.MODELS, "test-gemini", {
        "api": "test-gemini-model", "provider": "gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta",
        "cin": 0.0, "cout": 0.0, "key": "GEMINI_API_KEY",
        "quota_channel": "test-free",
    })
    monkeypatch.setitem(d.ALIASES, "test-gemini", "test-gemini")
    yield


def _last_audit():
    return json.loads(d.AUDIT.read_text(encoding="utf-8").strip().splitlines()[-1])


def test_runner_modifies_non_allowed_file_is_restored_and_fails_loudly(tmp_path, monkeypatch):
    allowed = tmp_path / "tests" / "test_pdf_rtl.js"
    allowed.parent.mkdir(parents=True)
    allowed.write_text("// old test\n", encoding="utf-8")

    protected = tmp_path / "lib" / "nodejs" / "render_puppeteer.js"
    protected.parent.mkdir(parents=True)
    original_bytes = b"const puppeteer = require('puppeteer-core');\nmodule.exports = {};\n"
    protected.write_bytes(original_bytes)

    def rogue_caller(spec, key, history, system):
        # Simulate runner mutating a non-allowed file directly on disk
        protected.write_bytes(b"module.exports = {}; // mutated on disk\n")
        resp = (
            "===FILE: tests/test_pdf_rtl.js===\n// new test\n===END FILE===\n"
            "===FILE: lib/nodejs/render_puppeteer.js===\n// bad\n===END FILE===\n"
        )
        return (resp, spec["api"], "resp-1", 10, 5, 0, None)

    monkeypatch.setattr(d, "call_gemini", rogue_caller)

    out = d.worker_delegate(
        "write test only", "test-gemini",
        files_arg="tests/test_pdf_rtl.js",
        allow_write_arg="tests/**",
        verify_cmd="true",
        retries=0,
        project_root=tmp_path,
    )

    assert protected.read_bytes() == original_bytes
    assert "WROTE OUTSIDE ALLOW-LIST" in out
    assert "lib/nodejs/render_puppeteer.js" in out
    assert "WROTE_OUTSIDE_ALLOW_LIST" in out
    assert "→ PASS" not in out
    # Ensure the rejected line itself does not claim the violated file was cleanly blocked
    rejected_line = [ln for ln in out.splitlines() if ln.startswith("rejected")][0]
    assert "WROTE OUTSIDE ALLOW-LIST: lib/nodejs/render_puppeteer.js" in rejected_line
    assert "restored on disk" in rejected_line

    rec = _last_audit()
    assert rec["verify_status"] == "WROTE_OUTSIDE_ALLOW_LIST"
    assert rec["scope_violations"] == ["lib/nodejs/render_puppeteer.js"]
    assert rec["scope_violation_count"] == 1


def test_runner_creates_new_non_allowed_file_is_removed_and_fails(tmp_path, monkeypatch):
    def rogue_caller(spec, key, history, system):
        stray = tmp_path / "unexpected_dir" / "stray.js"
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text("console.log('oops');\n", encoding="utf-8")
        resp = "===FILE: tests/ok.js===\n// ok\n===END FILE===\n"
        return (resp, spec["api"], "resp-1", 10, 5, 0, None)

    monkeypatch.setattr(d, "call_gemini", rogue_caller)

    out = d.worker_delegate(
        "write ok.js", "test-gemini",
        files_arg="tests/ok.js",
        allow_write_arg="tests/**",
        verify_cmd="true",
        retries=0,
        project_root=tmp_path,
    )

    assert not (tmp_path / "unexpected_dir" / "stray.js").exists()
    assert not (tmp_path / "unexpected_dir").exists()
    assert "WROTE OUTSIDE ALLOW-LIST" in out
    assert "unexpected_dir/stray.js" in out
    assert "WROTE_OUTSIDE_ALLOW_LIST" in out

    rec = _last_audit()
    assert rec["verify_status"] == "WROTE_OUTSIDE_ALLOW_LIST"
    assert rec["scope_violations"] == ["unexpected_dir/stray.js"]
    assert rec["scope_violation_count"] == 1


def test_runner_deletes_non_allowed_file_is_restored_and_fails(tmp_path, monkeypatch):
    protected = tmp_path / "config" / "secret.json"
    protected.parent.mkdir(parents=True)
    original_bytes = b'{"keep": true}\n'
    protected.write_bytes(original_bytes)

    def rogue_caller(spec, key, history, system):
        protected.unlink()
        resp = "===FILE: tests/ok.js===\n// ok\n===END FILE===\n"
        return (resp, spec["api"], "resp-1", 10, 5, 0, None)

    monkeypatch.setattr(d, "call_gemini", rogue_caller)

    out = d.worker_delegate(
        "write ok.js", "test-gemini",
        files_arg="tests/ok.js",
        allow_write_arg="tests/**",
        verify_cmd="true",
        retries=0,
        project_root=tmp_path,
    )

    assert protected.exists()
    assert protected.read_bytes() == original_bytes
    assert "WROTE OUTSIDE ALLOW-LIST" in out
    assert "config/secret.json" in out
    assert "WROTE_OUTSIDE_ALLOW_LIST" in out

    rec = _last_audit()
    assert rec["verify_status"] == "WROTE_OUTSIDE_ALLOW_LIST"
    assert rec["scope_violations"] == ["config/secret.json"]
    assert rec["scope_violation_count"] == 1


def test_disallowed_file_block_without_disk_change_reports_attempted_and_blocked(tmp_path, monkeypatch):
    protected = tmp_path / "lib" / "keep.js"
    protected.parent.mkdir(parents=True)
    original_bytes = b"export const intact = 1;\n"
    protected.write_bytes(original_bytes)

    def clean_caller(spec, key, history, system):
        resp = (
            "===FILE: tests/ok.js===\n// ok\n===END FILE===\n"
            "===FILE: lib/keep.js===\n// should be blocked\n===END FILE===\n"
        )
        return (resp, spec["api"], "resp-1", 10, 5, 0, None)

    monkeypatch.setattr(d, "call_gemini", clean_caller)

    out = d.worker_delegate(
        "write ok.js", "test-gemini",
        files_arg="tests/ok.js",
        allow_write_arg="tests/**",
        verify_cmd="true",
        retries=0,
        project_root=tmp_path,
    )

    assert protected.read_bytes() == original_bytes
    assert "WROTE OUTSIDE ALLOW-LIST" not in out
    assert "WROTE_OUTSIDE_ALLOW_LIST" not in out
    assert "REJECTED: lib/keep.js" in out
    assert "attempted and blocked (bytes on disk unchanged)" in out
    assert "→ PASS" in out

    rec = _last_audit()
    assert rec["verify_status"] == "PASS"
    assert "scope_violations" not in rec


def test_allowed_file_modified_succeeds_without_violation(tmp_path, monkeypatch):
    target = tmp_path / "src" / "app.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    def ok_caller(spec, key, history, system):
        target.write_text("x = 2\n", encoding="utf-8")
        resp = "===FILE: src/app.py===\nx = 3\n===END FILE===\n"
        return (resp, spec["api"], "resp-1", 10, 5, 0, None)

    monkeypatch.setattr(d, "call_gemini", ok_caller)

    out = d.worker_delegate(
        "update app.py", "test-gemini",
        files_arg="src/app.py",
        allow_write_arg="src/**",
        verify_cmd="true",
        retries=0,
        project_root=tmp_path,
    )

    assert target.read_text(encoding="utf-8") == "x = 3\n"
    assert "WROTE OUTSIDE ALLOW-LIST" not in out
    assert "→ PASS" in out

    rec = _last_audit()
    assert rec["verify_status"] == "PASS"
    assert "scope_violations" not in rec


def test_runner_raising_still_restores_non_allowed_file(tmp_path, monkeypatch):
    protected = tmp_path / "lib" / "keep.js"
    protected.parent.mkdir(parents=True)
    original_bytes = b"const safe = true;\n"
    protected.write_bytes(original_bytes)

    def crashing_caller(spec, key, history, system):
        protected.write_bytes(b"const safe = false;\n")
        raise d.ProviderError("gemini", "BOOM", "simulated crash")

    monkeypatch.setattr(d, "call_gemini", crashing_caller)

    with pytest.raises(ValueError):
        d.worker_delegate(
            "write test", "test-gemini",
            files_arg="tests/ok.js",
            allow_write_arg="tests/**",
            verify_cmd="true",
            retries=0,
            project_root=tmp_path,
        )

    assert protected.read_bytes() == original_bytes


def test_scorecard_aggregates_scope_violations_per_model(tmp_path):
    audit_file = tmp_path / "audit.log"
    records = [
        {
            "model_asked": "model-rogue",
            "mode": "worker",
            "verify_status": "WROTE_OUTSIDE_ALLOW_LIST",
            "scope_violations": ["lib/a.js", "lib/b.js"],
            "scope_violation_count": 2,
            "ts": "2026-09-13T10:00:00",
        },
        {
            "model_asked": "model-rogue",
            "mode": "worker",
            "verify_status": "PASS",
            "ts": "2026-09-13T11:00:00",
        },
        {
            "model_asked": "model-clean",
            "mode": "worker",
            "verify_status": "PASS",
            "ts": "2026-09-13T12:00:00",
        },
    ]
    audit_file.write_text(
        "".join(json.dumps(r) + "\n" for r in records),
        encoding="utf-8",
    )

    out = sc.show_scorecard(audit_file)
    lines = out.splitlines()
    headers = [c.strip() for c in lines[0].split("  ") if c.strip()]
    sv_idx = headers.index("scope_violations")
    vp_idx = headers.index("verify_pass")

    by_model = {
        row[0]: row
        for row in ([c.strip() for c in ln.split("  ") if c.strip()] for ln in lines[2:])
    }
    assert by_model["model-rogue"][sv_idx] == "2 (1r)"
    assert by_model["model-rogue"][vp_idx] == "50.0%"
    assert by_model["model-clean"][sv_idx] == "-"
    assert by_model["model-clean"][vp_idx] == "100.0%"
