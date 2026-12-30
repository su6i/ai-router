import json
from pathlib import Path

import delegate

import pytest

import doctor

@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_ROUTER_DOCTOR_HOME", str(tmp_path))
    return tmp_path

def test_isolation(fake_home):
    # The suite must never read or write the real ~/.claude.json — prove it
    # with a real, executable assertion (not just that the path getter
    # returns the fake path): the real file's mtime must be byte-identical
    # before and after every check that touches "home" runs against the
    # fake one.
    real_claude_json = Path.home() / ".claude.json"
    real_mtime_before = real_claude_json.stat().st_mtime if real_claude_json.exists() else None

    (fake_home / ".claude.json").write_text("{broken")
    doctor.check_mcp_registration()
    with pytest.raises(SystemExit):
        doctor.fix_mcp_registration()

    assert doctor._get_claude_json_path() == fake_home / ".claude.json"
    if real_mtime_before is not None:
        assert real_claude_json.stat().st_mtime == real_mtime_before
    else:
        assert not real_claude_json.exists()

def test_mcp_registration(fake_home, capsys):
    p = fake_home / ".claude.json"
    
    assert not doctor.check_mcp_registration()
    assert "FAIL" in capsys.readouterr().out
    
    p.write_text("{broken")
    assert not doctor.check_mcp_registration()
    assert "Unparseable" in capsys.readouterr().out
    
    p.write_text('{"mcpServers": []}')
    assert not doctor.check_mcp_registration()
    assert "not a JSON object" in capsys.readouterr().out
    
    p.write_text('{"mcpServers": {}}')
    assert not doctor.check_mcp_registration()
    assert "MISSING — not registered" in capsys.readouterr().out
    
    p.write_text(json.dumps({"mcpServers": {"ai-router": {"type": "stdio", "args": ["/wrong"]}}}))
    assert not doctor.check_mcp_registration()
    assert "STALE-PATH" in capsys.readouterr().out
    
    p.write_text(json.dumps({"mcpServers": {"ai-router": {"type": "stdio", "args": [str(doctor.REPO_ROOT / "mcp" / "server.py")]}}}))
    assert doctor.check_mcp_registration()
    assert "OK" in capsys.readouterr().out

def test_mcp_fix(fake_home):
    p = fake_home / ".claude.json"
    
    p.write_text("{broken")
    with pytest.raises(SystemExit):
        doctor.fix_mcp_registration()
    assert p.read_text() == "{broken"
    
    initial_data = {
        "userID": "abc123",
        "mcpServers": {
            "other": {"type": "stdio", "args": ["foo"]}
        }
    }
    p.write_text(json.dumps(initial_data))
    doctor.fix_mcp_registration()
    
    fixed_data = json.loads(p.read_text())
    assert fixed_data["userID"] == "abc123"
    assert fixed_data["mcpServers"]["other"] == {"type": "stdio", "args": ["foo"]}
    assert fixed_data["mcpServers"]["ai-router"]["args"][0] == str(doctor.REPO_ROOT / "mcp" / "server.py")
    
    doctor.fix_mcp_registration()
    assert json.loads(p.read_text()) == fixed_data

def test_mcp_handshake(capsys):
    assert doctor.check_mcp_handshake()
    assert "OK" in capsys.readouterr().out

def test_hooks_exist(fake_home, capsys):
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    
    valid_py = fake_home / "valid.py"
    valid_py.write_text("print('ok')")
    p.write_text(json.dumps({"hooks": {"PreToolUse": [{"type": "command", "command": f"python3 {valid_py}"}]}}))
    assert doctor.check_hooks_exist()
    assert "OK" in capsys.readouterr().out
    
    p.write_text(json.dumps({"hooks": {"PreToolUse": [{"type": "command", "command": f"python3 {fake_home}/nonexistent.py"}]}}))
    assert not doctor.check_hooks_exist()
    assert "FAIL" in capsys.readouterr().out
    
    err_py = fake_home / "err.py"
    err_py.write_text("def f(:\n")
    p.write_text(json.dumps({"hooks": {"PreToolUse": [{"type": "command", "command": f"python3 {err_py}"}]}}))
    assert not doctor.check_hooks_exist()
    assert "SyntaxError" in capsys.readouterr().out

def test_permissions_consistency(fake_home, capsys):
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    
    p.write_text(json.dumps({"permissions": {"allow": ["mcp__ai-router__nonexistent_tool"]}}))
    assert not doctor.check_permissions_consistency()
    assert "FAIL" in capsys.readouterr().out
    
    tools = doctor.get_server_tools()
    allowed = [f"mcp__ai-router__{t}" for t in tools]
    p.write_text(json.dumps({"permissions": {"allow": allowed}}))
    assert doctor.check_permissions_consistency()
    assert "OK" in capsys.readouterr().out

def test_vault_env(fake_home, monkeypatch, capsys):
    # AI_ROUTER_DATA_DIR overrides the VAULT root directly (matches
    # delegate.py's _vault_root() contract); the shared secrets dir stays
    # under agent-projects, resolved from AI_ROUTER_DOCTOR_HOME (fake_home)
    # via _get_home() since XDG_DATA_HOME is not set here.
    vault_dir = fake_home / "vault"
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(vault_dir))

    f1 = fake_home / ".local" / "share" / "agent-projects" / "_shared" / "secrets" / ".env"
    f2 = vault_dir / "secrets" / ".env"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f2.parent.mkdir(parents=True, exist_ok=True)
    
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    
    assert not doctor.check_vault_env()
    assert "FAIL" in capsys.readouterr().out
    
    f1.write_text("MINIMAX_API_KEY=dummy\nDEEPSEEK_API_KEY=dummy")
    f2.write_text("GROK_API_KEY=dummy")
    assert doctor.check_vault_env()
    assert "OK" in capsys.readouterr().out

def _isolate_vault(monkeypatch, tmp_path):
    """Point the rule-035 secrets lookup at an empty tree.

    Setting XDG_DATA_HOME / AI_ROUTER_DATA_DIR is NOT enough: delegate.py
    freezes AGENT_PROJECTS, VAULT and SECRETS_DIR into module-level constants
    at import time (delegate.py:191-199), so an env override applied after the
    import is silently ignored and load_env() keeps reading the real vault.
    Patch the constants themselves — otherwise these tests pass vacuously
    against the developer's live secrets.
    """
    vault = tmp_path / "vault"
    (vault / "secrets").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("AI_ROUTER_DATA_DIR", str(vault))
    monkeypatch.setattr(delegate, "AGENT_PROJECTS", tmp_path / "xdg" / "agent-projects")
    monkeypatch.setattr(delegate, "VAULT", vault)
    monkeypatch.setattr(delegate, "SECRETS_DIR", vault / "secrets")
    return vault


def test_postgres_absent_everywhere_warns(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    _isolate_vault(monkeypatch, tmp_path)
    # Neutralise the vault loader as well: this case asserts the "nothing
    # anywhere" branch. The resolver's own path handling is delegate.py's test,
    # not doctor's, and leaving it live let the real vault answer instead.
    monkeypatch.setattr(delegate, "load_env", lambda *a, **k: None)
    assert doctor.check_postgres()
    assert "WARN" in capsys.readouterr().out


def test_postgres_unreachable_warns_never_fails(monkeypatch, tmp_path, capsys):
    _isolate_vault(monkeypatch, tmp_path)
    monkeypatch.setenv("POSTGRES_DSN", "postgresql://u:p@127.0.0.1:1/db")
    assert doctor.check_postgres()
    out = capsys.readouterr().out
    assert "not reachable" in out
    assert "FAIL" not in out


def test_postgres_dsn_comes_from_the_vault(monkeypatch, tmp_path, capsys):
    """Regression: the DSN lives in the vault, not the ambient environment.

    Reading os.environ alone made this check report "not set" on a machine
    whose vault does define it — a check that could never fire. Port 1 is the
    discriminator: only the vault's DSN produces "not reachable" here, so a
    fall-through to the real (running) Postgres would fail this test.
    """
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    vault = _isolate_vault(monkeypatch, tmp_path)
    (vault / "secrets" / ".env").write_text(
        "POSTGRES_DSN=postgresql://u:p@127.0.0.1:1/db\n", encoding="utf-8")
    assert doctor.check_postgres()
    out = capsys.readouterr().out
    assert "not set" not in out
    assert "not reachable" in out


def test_launchd(capsys):
    res = doctor.check_launchd(labels=["com.fake.nonexistent.label.for.test"])
    assert res is True
    out = capsys.readouterr().out
    assert "WARN" in out
    assert "FAIL" not in out


def test_repo_root_is_the_main_checkout_not_a_worktree():
    """--fix writes REPO_ROOT into the user's global ~/.claude.json.

    Derived from __file__ alone, a run from a throwaway git worktree would
    repoint the global MCP registration at a temp directory that is deleted
    minutes later. A linked worktree's `.git` is a FILE; only the main
    checkout's is a directory — so this assertion holds wherever the suite runs
    and fails the moment the resolution regresses to the current checkout.
    """
    assert (doctor.REPO_ROOT / ".git").is_dir()
    assert (doctor.REPO_ROOT / "mcp" / "server.py").is_file()

def test_sessionstart_rag_missing_file_fails(monkeypatch, tmp_path, fake_home, capsys):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    assert not doctor.check_sessionstart_rag_hook()
    assert "FAIL" in capsys.readouterr().out


def test_sessionstart_rag_syntax_error_fails(monkeypatch, tmp_path, fake_home, capsys):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("def f(:\n")
    
    assert not doctor.check_sessionstart_rag_hook()
    out = capsys.readouterr().out
    assert "FAIL" in out
    assert "SyntaxError" in out


def test_sessionstart_rag_not_registered_warns(monkeypatch, tmp_path, fake_home, capsys):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("print('ok')\n")
    
    assert doctor.check_sessionstart_rag_hook()
    assert "WARN" in capsys.readouterr().out


def test_sessionstart_rag_registered_ok(monkeypatch, tmp_path, fake_home, capsys):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("print('ok')\n")
    
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [{"command": "python session_start_brief.py"}]
                }
            ]
        }
    }))
    
    assert doctor.check_sessionstart_rag_hook()
    assert "OK" in capsys.readouterr().out


def test_sessionstart_rag_fix_registers(monkeypatch, tmp_path, fake_home, capsys):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("print('ok')\n")
    
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    initial_data = {
        "hooks": {
            "PreToolUse": [{"type": "command", "command": "python foo.py"}],
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": "bash something-else.sh"}]
                }
            ]
        }
    }
    p.write_text(json.dumps(initial_data))
    
    doctor.fix_sessionstart_rag_hook()
    
    data = json.loads(p.read_text())
    pre_tool = data["hooks"]["PreToolUse"]
    assert len(pre_tool) == 1
    assert pre_tool[0]["command"] == "python foo.py"
    
    session_start = data["hooks"]["SessionStart"]
    assert len(session_start) == 1
    hooks_list = session_start[0]["hooks"]
    assert len(hooks_list) == 2
    assert hooks_list[0]["command"] == "bash something-else.sh"
    
    added_hook = hooks_list[1]
    assert "session_start_brief.py" in added_hook["command"]
    assert str(tmp_path) in added_hook["command"]
    
    assert doctor.check_sessionstart_rag_hook()
    assert "OK" in capsys.readouterr().out


def test_sessionstart_rag_fix_dedupes_legacy(monkeypatch, tmp_path, fake_home, capsys):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("print('ok')\n")
    
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    initial_data = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": "bash ~/.claude/hooks/session-resume-su6i.sh"}]
                }
            ]
        }
    }
    p.write_text(json.dumps(initial_data))
    
    doctor.fix_sessionstart_rag_hook()
    
    data = json.loads(p.read_text())
    hooks_list = data["hooks"]["SessionStart"][0]["hooks"]
    
    assert len(hooks_list) == 1
    assert "session_start_brief.py" in hooks_list[0]["command"]
    assert "session-resume-su6i.sh" not in hooks_list[0]["command"]


def test_sessionstart_rag_fix_is_idempotent(monkeypatch, tmp_path, fake_home):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("print('ok')\n")
    
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    initial_data = {
        "hooks": {
            "PreToolUse": [{"type": "command", "command": "python foo.py"}],
            "SessionStart": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": "bash something-else.sh"}]
                }
            ]
        }
    }
    p.write_text(json.dumps(initial_data))
    
    doctor.fix_sessionstart_rag_hook()
    data_after_first = p.read_text()
    
    doctor.fix_sessionstart_rag_hook()
    data_after_second = p.read_text()
    
    assert data_after_first == data_after_second


def test_sessionstart_rag_fix_atomic_write(monkeypatch, tmp_path, fake_home):
    monkeypatch.setattr(doctor, "REPO_ROOT", tmp_path)
    hook_file = tmp_path / "hooks" / "session_start_brief.py"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text("print('ok')\n")
    
    p = fake_home / ".claude" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{}")
    
    real_settings = Path.home() / ".claude" / "settings.json"
    real_mtime_before = real_settings.stat().st_mtime if real_settings.exists() else None
    
    doctor.fix_sessionstart_rag_hook()
    
    if real_mtime_before is not None:
        assert real_settings.stat().st_mtime == real_mtime_before
    else:
        assert not real_settings.exists()


def test_check_installed_only_skills(tmp_path, capsys):
    const_dir = tmp_path / "constitution" / "skills"
    const_dir.mkdir(parents=True)
    (const_dir / "shared.md").write_text("# Shared\n")

    inst_dir = tmp_path / "installed"
    inst_dir.mkdir()
    (inst_dir / "shared").mkdir()
    (inst_dir / "shared" / "SKILL.md").write_text("# Shared\n")

    # No installed-only skills -> OK
    assert doctor.check_installed_only_skills(
        installed_root=inst_dir, constitution_skills_dir=const_dir
    )
    out = capsys.readouterr().out
    assert out.startswith("OK  skills-installed-only")

    # Add installed-only skill -> WARN naming it
    (inst_dir / "rag-production").mkdir()
    (inst_dir / "rag-production" / "SKILL.md").write_text("# RAG\n")
    assert doctor.check_installed_only_skills(
        installed_root=inst_dir, constitution_skills_dir=const_dir
    )
    out = capsys.readouterr().out
    assert out.startswith("WARN  skills-installed-only")
    assert "rag-production" in out


def test_check_constitution_branch(tmp_path, capsys):
    import subprocess

    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    # Create bare "origin" repo and local clone on main
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)

    clone = tmp_path / "constitution"
    subprocess.run(["git", "clone", str(origin), str(clone)], check=True, capture_output=True)
    git(clone, "config", "user.email", "test@example.com")
    git(clone, "config", "user.name", "Test")
    (clone / "README.md").write_text("init\n")
    git(clone, "add", "README.md")
    git(clone, "commit", "-m", "init")
    git(clone, "push", "-u", "origin", "main")

    # On main and synced -> OK
    assert doctor.check_constitution_branch(constitution_dir=clone)
    out = capsys.readouterr().out
    assert out.startswith("OK  constitution-branch")

    # Checked out on feature branch -> WARN
    git(clone, "checkout", "-b", "fix/unmerged")
    assert doctor.check_constitution_branch(constitution_dir=clone)
    out = capsys.readouterr().out
    assert out.startswith("WARN  constitution-branch")
    assert "fix/unmerged" in out

    # Back on main, simulate local origin/main ahead by 1 commit (no network)
    git(clone, "checkout", "main")
    (clone / "second.md").write_text("second\n")
    git(clone, "add", "second.md")
    git(clone, "commit", "-m", "second")
    git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(clone, "reset", "--hard", "HEAD~1")

    assert doctor.check_constitution_branch(constitution_dir=clone)
    out = capsys.readouterr().out
    assert out.startswith("WARN  constitution-branch")
    assert "behind local origin/main" in out


def test_check_skills_index_sync(tmp_path, monkeypatch, capsys):
    import psycopg

    const_dir = tmp_path / "constitution" / "skills"
    const_dir.mkdir(parents=True)
    (const_dir / "a.md").write_text("# A\n")

    inst_dir = tmp_path / "installed"
    (inst_dir / "b" / "references").mkdir(parents=True)
    (inst_dir / "b" / "SKILL.md").write_text("# B\n")
    (inst_dir / "b" / "references" / "ref.md").write_text("# Ref\n")
    (inst_dir / "b" / "references" / "ref.fa.md").write_text("# FA\n")
    # Expected source count: a.md + b/SKILL.md + b/references/ref.md = 3

    class FakeCursor:
        def __init__(self, count):
            self._count = count
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, *args, **kwargs): pass
        def fetchone(self): return (self._count,)

    class FakeConn:
        def __init__(self, count):
            self._count = count
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return FakeCursor(self._count)

    # Matching count -> OK
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: FakeConn(3))
    assert doctor.check_skills_index_sync(
        installed_root=inst_dir, constitution_skills_dir=const_dir, dsn="postgresql://dummy"
    )
    out = capsys.readouterr().out
    assert out.startswith("OK  skills-index-sync")
    assert "(3)" in out

    # Mismatched count -> FAIL
    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: FakeConn(1))
    assert not doctor.check_skills_index_sync(
        installed_root=inst_dir, constitution_skills_dir=const_dir, dsn="postgresql://dummy"
    )
    out = capsys.readouterr().out
    assert out.startswith("FAIL  skills-index-sync")
    assert "(1) != source skill files (3)" in out


def test_audit_mcp_registrations_classifies_all_states(tmp_path, capsys):
    # Create a fake repo with mcp/server.py and .venv/bin/python
    repo_ok = tmp_path / "repo_ok"
    server_ok = repo_ok / "mcp" / "server.py"
    venv_ok = repo_ok / ".venv" / "bin" / "python"
    server_ok.parent.mkdir(parents=True)
    venv_ok.parent.mkdir(parents=True)
    server_ok.write_text("# stub\n")
    venv_ok.write_text("# stub\n")

    # Create a fake repo with mcp/server.py but NO .venv
    repo_no_venv = tmp_path / "repo_no_venv"
    server_no_venv = repo_no_venv / "mcp" / "server.py"
    server_no_venv.parent.mkdir(parents=True)
    server_no_venv.write_text("# stub\n")

    claude_json = tmp_path / "claude.json"
    claude_json.write_text(json.dumps({
        "mcpServers": {
            "ai-router": {"type": "stdio", "command": str(venv_ok), "args": [str(server_ok)]}
        },
        "projects": {
            "/proj/reexec": {
                "mcpServers": {
                    "ai-router": {"type": "stdio", "command": "python3", "args": [str(server_ok)]}
                }
            },
            "/proj/novenv": {
                "mcpServers": {
                    "ai-router": {"type": "stdio", "command": "python3", "args": [str(server_no_venv)]}
                }
            },
            "/proj/relative": {
                "mcpServers": {
                    "ai-router": {"type": "stdio", "command": "python3", "args": ["mcp/server.py"]}
                }
            },
        },
    }))

    mcp_json = tmp_path / ".mcp.json"
    mcp_json.write_text(json.dumps({
        "mcpServers": {
            "ai-router": {
                "type": "stdio",
                "command": "python3",
                "args": [str(tmp_path / "missing" / "mcp" / "server.py")],
            }
        }
    }))

    bad_json = tmp_path / "bad.mcp.json"
    bad_json.write_text("{not valid json")

    entries = doctor.audit_mcp_registrations(
        claude_json_path=claude_json,
        mcp_json_paths=[mcp_json, bad_json],
    )
    by_key = {(Path(e["config_path"]).name, e["scope"]): e["status"] for e in entries}
    assert by_key[("claude.json", "user")] == "ok-pinned"
    assert by_key[("claude.json", "project:/proj/reexec")] == "ok-reexec"
    assert by_key[("claude.json", "project:/proj/novenv")] == "broken-missing-venv"
    assert by_key[("claude.json", "project:/proj/relative")] == "broken-relative"
    assert by_key[(".mcp.json", "user")] == "broken-wrong-path"
    assert by_key[("bad.mcp.json", "file")] == "invalid-json"

    # check_mcp_registrations_audit fails when broken/invalid entries exist
    assert not doctor.check_mcp_registrations_audit(
        claude_json_path=claude_json,
        mcp_json_paths=[mcp_json, bad_json],
    )
    out = capsys.readouterr().out
    assert "OK  mcp-registration-audit" in out
    assert "FAIL  mcp-registration-audit" in out

    # Clean config passes
    clean_json = tmp_path / "clean.json"
    clean_json.write_text(json.dumps({
        "mcpServers": {
            "ai-router": {"type": "stdio", "command": str(venv_ok), "args": [str(server_ok)]}
        }
    }))
    assert doctor.check_mcp_registrations_audit(claude_json_path=clean_json, mcp_json_paths=[])
