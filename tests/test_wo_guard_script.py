"""Host-independent tests for scripts/wo_guard.sh — WO-0078 / T-1006."""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "wo_guard.sh"


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(  # noqa: PLW1510
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r.stdout


def _init_repo(tmp_path: Path, branch: str = "feat/wo-guard-test") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    # Avoid "main"/"master" because global pre-commit hooks block direct commits there.
    _git(repo, "init", "-q", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "seed.txt").write_text("seed\n")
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


def test_require_commit_fails_when_head_at_base(tmp_path: Path):
    branch = "feat/no-commit-yet"
    repo, base_sha = _init_repo(tmp_path, branch=branch)
    short_base = _git(repo, "rev-parse", "--short", base_sha).strip()

    result = _run_guard(
        "--repo", str(repo),
        "--branch", branch,
        "--base", base_sha,
        "--require-commit",
    )

    assert result.returncode == 1, (
        f"expected fail with 0 commits, got {result.returncode}\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    assert branch in result.stderr
    assert short_base in result.stderr
    assert "HEAD has not moved" in result.stderr
    assert "commits_on_top_of_base=0" in result.stderr


def test_require_commit_passes_with_commit_above_base(tmp_path: Path):
    branch = "feat/has-commit"
    repo, base_sha = _init_repo(tmp_path, branch=branch)
    (repo / "work.txt").write_text("done\n")
    _git(repo, "add", "work.txt")
    _git(repo, "commit", "-q", "-m", "feat: add work")

    result = _run_guard(
        "--repo", str(repo),
        "--branch", branch,
        "--base", base_sha,
        "--require-commit",
    )

    assert result.returncode == 0, (
        f"expected pass with 1 commit, got {result.returncode}\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    receipt = _parse_receipt(result.stdout)
    assert receipt["branch"] == branch
    assert receipt["commits_on_top_of_base"] == "1"
    assert receipt["files_changed_vs_base"] == "1"
    assert receipt["uncommitted_paths"] == "0"
    assert receipt["verify_exit"] == "0"


def test_without_require_commit_flag_preserves_legacy_behavior(tmp_path: Path):
    branch = "feat/legacy-no-flag"
    repo, base_sha = _init_repo(tmp_path, branch=branch)

    result = _run_guard(
        "--repo", str(repo),
        "--branch", branch,
        "--base", base_sha,
    )

    assert result.returncode == 0, (
        f"expected legacy pass without --require-commit, got {result.returncode}\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    receipt = _parse_receipt(result.stdout)
    assert receipt["commits_on_top_of_base"] == "0"
    assert receipt["uncommitted_paths"] == "0"


def test_stray_untracked_file_after_commit_shows_in_receipt(tmp_path: Path):
    branch = "feat/stray-file"
    repo, base_sha = _init_repo(tmp_path, branch=branch)
    (repo / "work.txt").write_text("done\n")
    _git(repo, "add", "work.txt")
    _git(repo, "commit", "-q", "-m", "feat: add work")
    # Simulate the WO-ARX-0142 leftover untracked COMMIT_EDITMSG.
    (repo / "COMMIT_EDITMSG").write_text("stray message\n")

    result = _run_guard(
        "--repo", str(repo),
        "--branch", branch,
        "--base", base_sha,
        "--require-commit",
    )

    assert result.returncode == 0, (
        f"expected pass with stray untracked file reported, got {result.returncode}\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    receipt = _parse_receipt(result.stdout)
    assert receipt["commits_on_top_of_base"] == "1"
    assert int(receipt["uncommitted_paths"]) > 0
