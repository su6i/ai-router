"""Host-independent tests for T-985 (--require-score in scripts/wo_guard.sh).

All git repos and audit.log files live in tmp_path; the real vault is never read.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "wo_guard.sh"
sys.path.insert(0, str(ROOT / "src"))
import scorecard as sc  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(  # noqa: PLW1510
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r.stdout


def _init_repo(tmp_path: Path, branch: str = "feat/score-guard-test") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "seed.txt")
    _git(repo, "commit", "-q", "-m", "chore: seed")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()
    return repo, base_sha


def _parse_receipt(stdout: str) -> dict[str, str]:
    lines = stdout.splitlines()
    start = lines.index("===WO-GUARD-RECEIPT===")
    end = lines.index("===END-WO-GUARD-RECEIPT===")
    receipt: dict[str, str] = {}
    for line in lines[start + 1 : end]:
        if "=" in line:
            k, v = line.split("=", 1)
            receipt[k] = v
    return receipt


def _run_guard(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: PLW1510
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def _write_jsonl(path: Path, rows: list[object]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_require_score_missing_audit_log_fails_with_hint(tmp_path: Path):
    repo, base_sha = _init_repo(tmp_path)
    missing_log = tmp_path / "does-not-exist" / "audit.log"

    result = _run_guard(
        "--repo", str(repo),
        "--branch", "feat/score-guard-test",
        "--base", base_sha,
        "--require-score", "T-985",
        "--audit-log", str(missing_log),
    )

    assert result.returncode == 1
    assert "missing_audit_log" in result.stderr
    assert "delegate.py --score" in result.stderr
    assert "--task T-985" in result.stderr


def test_require_score_worker_rows_only_fails(tmp_path: Path):
    repo, base_sha = _init_repo(tmp_path)
    audit_log = _write_jsonl(
        tmp_path / "audit.log",
        [
            {
                "ts": "2026-12-30T01:00:00+00:00",
                "mode": "worker",
                "model_asked": "gemini-helium-medium",
                "task": "T-985",
                "verify_status": "PASS",
            },
        ],
    )

    result = _run_guard(
        "--repo", str(repo),
        "--branch", "feat/score-guard-test",
        "--base", base_sha,
        "--require-score", "T-985",
        "--audit-log", str(audit_log),
    )

    assert result.returncode == 1
    assert "no_matching_score" in result.stderr
    assert "--score" in result.stderr


def test_require_score_different_task_fails(tmp_path: Path):
    repo, base_sha = _init_repo(tmp_path)
    audit_log = _write_jsonl(
        tmp_path / "audit.log",
        [
            {
                "ts": "2026-12-30T01:00:00+00:00",
                "mode": "review",
                "model_asked": "gemini-helium-medium",
                "quality": 4,
                "note": "other task",
                "task": "T-999",
                "by": "architect",
            },
        ],
    )

    result = _run_guard(
        "--repo", str(repo),
        "--branch", "feat/score-guard-test",
        "--base", base_sha,
        "--require-score", "T-985",
        "--audit-log", str(audit_log),
    )

    assert result.returncode == 1
    assert "no_matching_score" in result.stderr
    assert "T-985" in result.stderr


@pytest.mark.parametrize("bad_quality", [0, 6, "4", True])
def test_require_score_invalid_quality_fails(tmp_path: Path, bad_quality: object):
    repo, base_sha = _init_repo(tmp_path)
    audit_log = _write_jsonl(
        tmp_path / "audit.log",
        [
            {
                "ts": "2026-12-30T01:00:00+00:00",
                "mode": "review",
                "model_asked": "gemini-helium-medium",
                "quality": bad_quality,
                "note": "bad quality value",
                "task": "T-985",
                "by": "architect",
            },
        ],
    )

    result = _run_guard(
        "--repo", str(repo),
        "--branch", "feat/score-guard-test",
        "--base", base_sha,
        "--require-score", "T-985",
        "--audit-log", str(audit_log),
    )

    assert result.returncode == 1
    assert "no_matching_score" in result.stderr


def test_require_score_valid_record_passes_and_emits_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AI_ROUTER_REVIEWER", "architect-1")
    repo, base_sha = _init_repo(tmp_path)
    audit_log = tmp_path / "audit.log"
    sc.record_review_score(
        audit_log,
        model="gemini-helium-medium",
        quality=5,
        note="clean implementation",
        task="t-985",
    )

    result = _run_guard(
        "--repo", str(repo),
        "--branch", "feat/score-guard-test",
        "--base", base_sha,
        "--require-score", " T-985 ",
        "--audit-log", str(audit_log),
    )

    assert result.returncode == 0, (
        f"expected pass with valid score, got {result.returncode}\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    receipt = _parse_receipt(result.stdout)
    assert receipt["score_task"].strip() == "T-985"
    assert receipt["score_present"] == "1"


def test_without_require_score_flag_skips_check(tmp_path: Path):
    repo, base_sha = _init_repo(tmp_path)

    result = _run_guard(
        "--repo", str(repo),
        "--branch", "feat/score-guard-test",
        "--base", base_sha,
    )

    assert result.returncode == 0
    receipt = _parse_receipt(result.stdout)
    assert receipt["score_task"] == "none"
    assert receipt["score_present"] == "skipped"


def test_has_review_score_skips_malformed_and_unsigned_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit_log = tmp_path / "audit.log"
    audit_log.write_text(
        "{{not valid json\n"
        + json.dumps("not-a-dict") + "\n"
        + json.dumps({
            "mode": "review",
            "model_asked": "m",
            "quality": 5,
            "task": "T-985",
            "by": "unattributed",
        }) + "\n",
        encoding="utf-8",
    )
    res_before = sc.has_review_score(audit_log, "T-985")
    assert res_before["ok"] is False
    assert res_before["reason"] == "no_matching_score"

    monkeypatch.setenv("AI_ROUTER_REVIEWER", "reviewer-ok")
    sc.record_review_score(audit_log, model="m", quality=4, note="verified", task="T-985")
    res_after = sc.has_review_score(audit_log, "T-985")
    assert res_after["ok"] is True
    assert res_after["count"] == 1
    assert res_after["latest"]["quality"] == 4
    assert res_after["latest"]["by"] == "reviewer-ok"
