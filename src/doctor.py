import argparse
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

def _repo_root() -> Path:
    """The MAIN checkout, not whatever worktree this file happens to sit in.

    `--fix` writes this path into the user's global ~/.claude.json. Derived from
    `__file__` alone, a run from a throwaway git worktree would repoint the
    global registration at a temp directory that is deleted minutes later — the
    exact class of breakage doctor exists to catch. `--git-common-dir` resolves
    to the main checkout's `.git` from every linked worktree, so its parent is
    the durable repo root. Falls back to the file's own location outside git.
    """
    here = Path(__file__).resolve().parent.parent
    try:
        out = subprocess.run(
            ["git", "-C", str(here), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        if out:
            return Path(out).resolve().parent
    except Exception:
        pass
    return here


REPO_ROOT = _repo_root()

def _get_home():
    env_home = os.environ.get("AI_ROUTER_DOCTOR_HOME")
    return Path(env_home) if env_home else Path.home()

def _get_claude_json_path():
    return _get_home() / ".claude.json"

def _get_settings_json_path():
    return _get_home() / ".claude" / "settings.json"

def _sync_hooks_module():
    """Import scripts/sync_hooks.py (not a package, so it goes on sys.path)."""
    scripts_dir = REPO_ROOT / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import sync_hooks
    return sync_hooks

def check_hooks_sync(fix: bool = False):
    """Every Claude Code config dir must carry the canonical hook set.

    `check_hooks_exist` only ever looked at `~/.claude/settings.json`, so a
    second account (`~/.config/claude-acc2`) ran for weeks with an empty
    `hooks` block — no code_lookup gate, no delegate nudge, no layer guard —
    and every check on this machine still said OK.
    """
    try:
        sh = _sync_hooks_module()
        canonical = sh.render_canonical()
        dirs = sh.discover_config_dirs()
    except Exception as e:
        print(f"FAIL  hooks-sync  Cannot evaluate hook sync: {e}")
        return False

    drifted = []
    for cfg in dirs:
        n, _added, err = sh.sync_dir(cfg, canonical, apply=fix)
        if err:
            print(f"FAIL  hooks-sync  {cfg}: {err}")
            return False
        if n:
            drifted.append(f"{cfg} ({n} hook(s))")

    if not drifted:
        print(f"OK  hooks-sync  Canonical hooks present in all {len(dirs)} config dir(s)")
        return True
    if fix:
        print(f"OK  hooks-sync  Installed missing hooks into: {', '.join(drifted)}")
        return True
    print(f"WARN  hooks-sync  Missing canonical hooks in: {', '.join(drifted)} — run with --fix")
    return True

def get_server_tools():
    server_path = REPO_ROOT / "mcp" / "server.py"
    try:
        content = server_path.read_text(encoding="utf-8")
    except Exception:
        return set()
    tools = set()
    for match in re.finditer(r'^def handle_(\w+)\(args: dict\)', content, re.MULTILINE):
        name = match.group(1)
        if name not in {"tools_call", "request"}:
            tools.add(name)
    return tools

def _classify_ai_router_entry(config_path: Path, scope: str, entry: dict) -> dict:
    """Classify a single ai-router MCP registration entry without modifying anything."""
    command = entry.get("command", "")
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    base = {
        "config_path": str(config_path),
        "scope": scope,
        "command": command,
        "args": args,
    }
    if not args or not isinstance(args[0], str) or not Path(args[0]).is_absolute():
        return {**base, "status": "broken-relative", "detail": "server script path missing or not absolute"}

    server_path = Path(args[0])
    if not server_path.exists():
        return {**base, "status": "broken-wrong-path", "detail": f"server script not found: {server_path}"}

    venv_python = server_path.parent.parent / ".venv" / "bin" / "python"
    if not venv_python.exists():
        return {**base, "status": "broken-missing-venv", "detail": f"venv python missing: {venv_python}"}

    if isinstance(command, str) and Path(command).is_absolute():
        cmd_path = Path(command)
        if cmd_path.exists() and cmd_path.resolve() == venv_python.resolve():
            return {**base, "status": "ok-pinned", "detail": f"pinned to {venv_python}"}
        if not cmd_path.exists():
            return {**base, "status": "broken-wrong-path", "detail": f"command not found: {command}"}
        return {**base, "status": "ok-reexec", "detail": f"command {command} will re-exec into {venv_python}"}

    if command in ("python3", "python"):
        return {**base, "status": "ok-reexec", "detail": f"bare {command!r} will re-exec into {venv_python}"}

    return {**base, "status": "ok-reexec", "detail": f"command {command!r} relies on re-exec into {venv_python}"}


def audit_mcp_registrations(
    claude_json_path: Path | None = None,
    mcp_json_paths: list[Path] | None = None,
) -> list[dict]:
    """Read-only audit of ai-router MCP registrations in Claude config files.

    Inspects top-level ``mcpServers.ai-router`` and per-project
    ``projects.<path>.mcpServers.ai-router`` in ``claude_json_path`` (defaults
    to ``_get_claude_json_path()``), plus any project-level ``.mcp.json`` files
    passed in ``mcp_json_paths``. Never writes to any file.
    """
    results: list[dict] = []
    targets: list[tuple[Path, bool]] = []
    cj = claude_json_path if claude_json_path is not None else _get_claude_json_path()
    if cj.exists():
        targets.append((cj, True))
    for mp in mcp_json_paths or []:
        if mp.exists():
            targets.append((mp, False))

    for cfg_path, check_projects in targets:
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as e:
            results.append({
                "config_path": str(cfg_path),
                "scope": "file",
                "command": "",
                "args": [],
                "status": "invalid-json",
                "detail": str(e),
            })
            continue
        if not isinstance(data, dict):
            continue
        top = data.get("mcpServers")
        if isinstance(top, dict) and isinstance(top.get("ai-router"), dict):
            results.append(_classify_ai_router_entry(cfg_path, "user", top["ai-router"]))
        if check_projects and isinstance(data.get("projects"), dict):
            for proj_key, proj_val in data["projects"].items():
                if not isinstance(proj_val, dict):
                    continue
                p_servers = proj_val.get("mcpServers")
                if isinstance(p_servers, dict) and isinstance(p_servers.get("ai-router"), dict):
                    results.append(
                        _classify_ai_router_entry(cfg_path, f"project:{proj_key}", p_servers["ai-router"])
                    )
    return results


def check_mcp_registrations_audit(
    claude_json_path: Path | None = None,
    mcp_json_paths: list[Path] | None = None,
) -> bool:
    """Print read-only audit status for every discovered ai-router MCP registration."""
    entries = audit_mcp_registrations(
        claude_json_path=claude_json_path,
        mcp_json_paths=mcp_json_paths,
    )
    if not entries:
        print("WARN  mcp-registration-audit  No ai-router MCP registrations found")
        return True
    ok = True
    for e in entries:
        status = e["status"]
        if status.startswith("ok-"):
            print(f"OK  mcp-registration-audit  {e['config_path']} [{e['scope']}] {status}: {e['detail']}")
        else:
            ok = False
            print(f"FAIL  mcp-registration-audit  {e['config_path']} [{e['scope']}] {status}: {e['detail']}")
    return ok


def check_mcp_registration():
    p = _get_claude_json_path()
    if not p.exists():
        print("FAIL  mcp-registration  File missing")
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"FAIL  mcp-registration  Unparseable JSON: {e}")
        return False
    
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        print("FAIL  mcp-registration  mcpServers is not a JSON object")
        return False
        
    ai_router = mcp_servers.get("ai-router")
    if not ai_router:
        print("FAIL  mcp-registration  MISSING — not registered")
        return False
        
    expected_path = str(REPO_ROOT / "mcp" / "server.py")
    actual_type = ai_router.get("type")
    actual_args = ai_router.get("args", [])
    
    if actual_type != "stdio" or not actual_args or actual_args[0] != expected_path:
        actual_path = actual_args[0] if actual_args else "none"
        print(f"FAIL  mcp-registration  STALE-PATH — registered but points at {actual_path}")
        return False
        
    print("OK  mcp-registration  MCP server is correctly registered")
    return True

def fix_mcp_registration():
    p = _get_claude_json_path()
    expected_path = str(REPO_ROOT / "mcp" / "server.py")
    manual_repair = f"claude mcp add --scope user ai-router python3 {expected_path}"
    
    if not p.exists():
        print("Cannot fix: file missing. Run:")
        print(manual_repair)
        sys.exit(1)
        
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        print("Cannot fix: unparseable JSON. Run:")
        print(manual_repair)
        sys.exit(1)
        
    mcp_servers = data.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        print("Cannot fix: mcpServers is not a JSON object. Run:")
        print(manual_repair)
        sys.exit(1)
        
    ai_router = mcp_servers.get("ai-router")
    expected_entry = {
        "type": "stdio",
        "command": "python3",
        "args": [expected_path],
        "env": {}
    }
    
    if ai_router == expected_entry:
        print("already OK")
        return
        
    bak = p.with_name(f".claude.json.bak.{datetime.now().strftime('%Y%m%dT%H%M%S')}")
    shutil.copy2(p, bak)
    
    mcp_servers["ai-router"] = expected_entry
    new_content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    
    fd, tmp_path = tempfile.mkstemp(dir=p.parent, prefix=".claude.json.tmp.")
    try:
        with os.fdopen(fd, 'w', encoding="utf-8") as f:
            f.write(new_content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, p)
    except Exception as e:
        os.unlink(tmp_path)
        raise e


def _sessionstart_rag_hook_path() -> Path:
    return REPO_ROOT / "hooks" / "session_start_brief.py"


def _sessionstart_rag_registered() -> bool:
    """True iff settings.json has a SessionStart hook entry whose command
    mentions session_start_brief.py, anywhere under hooks.SessionStart[*].hooks[*]."""
    p = _get_settings_json_path()
    if not p.exists():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return False
    session_start = data.get("hooks", {}).get("SessionStart", [])
    if not isinstance(session_start, list):
        return False
    for block in session_start:
        if not isinstance(block, dict):
            continue
        for h in block.get("hooks", []):
            if isinstance(h, dict) and "session_start_brief.py" in h.get("command", ""):
                return True
    return False


def check_sessionstart_rag_hook():
    hook_path = _sessionstart_rag_hook_path()
    if not hook_path.is_file():
        print(f"FAIL  sessionstart-rag  Hook file missing: {hook_path}")
        return False
    try:
        src = hook_path.read_text(encoding="utf-8")
        compile(src, str(hook_path), "exec")
    except SyntaxError as e:
        print(f"FAIL  sessionstart-rag  SyntaxError in hook: {e}")
        return False
    except Exception as e:
        print(f"FAIL  sessionstart-rag  Error reading hook: {e}")
        return False

    if _sessionstart_rag_registered():
        print("OK  sessionstart-rag  Hook exists, compiles, and is registered in SessionStart")
        return True
    print("WARN  sessionstart-rag  Hook exists but is not registered in settings.json SessionStart — run with --fix")
    return True


def fix_sessionstart_rag_hook():
    """Idempotent. Registers hooks/session_start_brief.py in settings.json's
    SessionStart matcher "*" array, and removes the legacy
    session-resume-su6i.sh entry if present (never both at once — continuity
    context must not be injected twice). Atomic write only: temp file in the
    same directory, fsync, os.replace — mirrors fix_mcp_registration()."""
    p = _get_settings_json_path()
    hook_path = _sessionstart_rag_hook_path()
    expected_command = f"uv run --directory {REPO_ROOT} python {hook_path}"

    if not p.exists():
        print(f"Cannot fix: {p} missing.")
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        print(f"Cannot fix: {p} is unparseable JSON.")
        return

    hooks = data.setdefault("hooks", {})
    session_start = hooks.setdefault("SessionStart", [])
    if not isinstance(session_start, list):
        print("Cannot fix: hooks.SessionStart is not a list.")
        return

    star_block = None
    for block in session_start:
        if isinstance(block, dict) and block.get("matcher") == "*":
            star_block = block
            break
    if star_block is None:
        star_block = {"matcher": "*", "hooks": []}
        session_start.append(star_block)

    hook_list = star_block.setdefault("hooks", [])

    already_registered = any(
        isinstance(h, dict) and "session_start_brief.py" in h.get("command", "")
        for h in hook_list
    )
    deduped = [
        h for h in hook_list
        if not (isinstance(h, dict) and "session-resume-su6i.sh" in h.get("command", ""))
    ]
    legacy_removed = len(deduped) != len(hook_list)
    hook_list[:] = deduped

    if not already_registered:
        hook_list.append({
            "type": "command",
            "command": expected_command,
            "timeout": 10,
            "statusMessage": "▶️ su6i — session continuity (RAG)",
        })

    if already_registered and not legacy_removed:
        print("already OK")
        return

    new_content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_path = tempfile.mkstemp(dir=p.parent, prefix=".settings.json.tmp.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, p)
    except Exception as e:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise e

def check_mcp_handshake():
    server_path = str(REPO_ROOT / "mcp" / "server.py")
    proc = subprocess.Popen(
        [sys.executable, server_path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1
    )
    
    try:
        proc.stdin.write('{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "doctor", "version": "0.0.1"}}}\n')
        proc.stdin.flush()
        
        r, _, _ = select.select([proc.stdout], [], [], 5.0)
        if not r:
            print("FAIL  mcp-handshake  Timeout waiting for initialize response")
            return False
            
        line = proc.stdout.readline()
        try:
            json.loads(line)
        except Exception as e:
            print(f"FAIL  mcp-handshake  Malformed initialize response: {e}")
            return False
            
        proc.stdin.write('{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
        proc.stdin.write('{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}\n')
        proc.stdin.flush()
        
        r, _, _ = select.select([proc.stdout], [], [], 5.0)
        if not r:
            print("FAIL  mcp-handshake  Timeout waiting for tools/list response")
            return False
            
        line = proc.stdout.readline()
        try:
            tools_res = json.loads(line)
        except Exception as e:
            print(f"FAIL  mcp-handshake  Malformed tools/list response: {e}")
            return False
            
        actual_tools = {t.get("name") for t in tools_res.get("result", {}).get("tools", [])}
        expected_tools = get_server_tools()
        
        if actual_tools != expected_tools:
            missing = expected_tools - actual_tools
            extra = actual_tools - expected_tools
            msg = []
            if missing:
                msg.append(f"missing {missing}")
            if extra:
                msg.append(f"extra {extra}")
            print(f"FAIL  mcp-handshake  Tool sets differ: {', '.join(msg)}")
            return False
            
        print(f"OK  mcp-handshake  {len(actual_tools)} tools served correctly")
        return True
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

def check_hooks_exist():
    p = _get_settings_json_path()
    if not p.exists():
        print("WARN  hooks-exist  settings.json not found")
        return True
    
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"FAIL  hooks-exist  Unparseable settings.json: {e}")
        return False
        
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        print("OK  hooks-exist  No hooks defined")
        return True
        
    failures = []
    for hook_list in hooks.values():
        if not isinstance(hook_list, list):
            continue
        for hook in hook_list:
            if not isinstance(hook, dict) or hook.get("type") != "command":
                continue
            cmd = hook.get("command", "")
            matches = re.findall(r'(\S+\.py)', cmd)
            for m in matches:
                m = m.strip("'\"")
                if m.startswith("~"):
                    path_str = os.path.expanduser(m)
                else:
                    path_str = m
                path = Path(path_str)
                if not path.exists():
                    failures.append(f"Missing: {path} (from command: {cmd})")
                    continue
                
                try:
                    src = path.read_text(encoding="utf-8")
                    compile(src, str(path), "exec")
                except SyntaxError as e:
                    failures.append(f"SyntaxError in {path}: {e}")
                except Exception as e:
                    failures.append(f"Error reading {path}: {e}")
                    
    if failures:
        print("FAIL  hooks-exist  Missing or invalid hooks:")
        for f in failures:
            print(f"  - {f}")
        return False
        
    print("OK  hooks-exist  All referenced python hooks exist and compile")
    return True

def check_permissions_consistency():
    p = _get_settings_json_path()
    if not p.exists():
        print("WARN  permissions-consistency  settings.json not found")
        return True
        
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        print("FAIL  permissions-consistency  Unparseable settings.json")
        return False
        
    allowed = data.get("permissions", {}).get("allow", [])
    allow_set = set()
    for a in allowed:
        m = re.match(r'^mcp__ai-router__(\w+)$', a)
        if m:
            allow_set.add(m.group(1))
            
    expected = get_server_tools()
    
    if allow_set != expected:
        missing = expected - allow_set
        extra = allow_set - expected
        msg = []
        if missing:
            msg.append(f"served but not allow-listed: {missing}")
        if extra:
            msg.append(f"allow-listed but not served: {extra}")
        print(f"FAIL  permissions-consistency  Permissions mismatch: {', '.join(msg)}")
        return False
        
    print("OK  permissions-consistency  Permissions exactly match served tools")
    return True

def check_launchd(labels=None):
    if labels is None:
        labels = [
            "com.ai-router.rag-sweep",
            "com.su6i.vault-export",
            "com.su6i.rag-interval-review"
        ]
    uid = os.getuid()
    all_ok = True
    
    for label in labels:
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        if not plist_path.exists():
            print(f"WARN  launchd:{label}  plist not installed")
            continue
            
        try:
            res = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], 
                                 capture_output=True, text=True, timeout=10)
        except FileNotFoundError:
            print(f"FAIL  launchd:{label}  launchctl not found")
            all_ok = False
            continue
        except Exception as e:
            print(f"FAIL  launchd:{label}  launchctl error: {e}")
            all_ok = False
            continue
            
        if res.returncode != 0 or "could not find service" in res.stdout.lower() or "could not find service" in res.stderr.lower():
            print(f"FAIL  launchd:{label}  plist present but not loaded")
            all_ok = False
            continue
            
        m = re.search(r"last exit code = (-?\d+)", res.stdout)
        if m:
            code = int(m.group(1))
            if code == 0:
                print(f"OK  launchd:{label}  loaded and exited 0")
            else:
                print(f"FAIL  launchd:{label}  last exit code = {code}")
                all_ok = False
        else:
            print(f"OK  launchd:{label}  not yet run")
            
    return all_ok

def check_vault_env():
    sys.path.insert(0, str(REPO_ROOT / "src"))
    try:
        import delegate
    except Exception as e:
        print(f"FAIL  vault-env  Failed to import delegate: {e}")
        return False
    finally:
        sys.path.pop(0)
        
    expected_keys = set()
    for spec in delegate.MODELS.values():
        key = spec.get("key")
        if key:
            expected_keys.add(key)
            
    # Mirrors delegate.py's _agent_projects_root()/_vault_root(): the shared
    # secrets dir always lives under agent-projects (XDG_DATA_HOME, else
    # <home>/.local/share), independent of any override; AI_ROUTER_DATA_DIR
    # (despite its name) overrides the VAULT root itself, not a data
    # subdirectory of it — see delegate.py's _vault_root().
    xdg = os.environ.get("XDG_DATA_HOME")
    agent_projects_root = Path(xdg).expanduser() if xdg else _get_home() / ".local" / "share" / "agent-projects"

    vault_override = os.environ.get("AI_ROUTER_DATA_DIR")
    vault_root = Path(vault_override).expanduser() if vault_override else agent_projects_root / "ai-router"

    env_files = [
        agent_projects_root / "_shared" / "secrets" / ".env",
        vault_root / "secrets" / ".env",
    ]
    
    present_keys = set()
    for f in env_files:
        if f.exists():
            try:
                content = f.read_text(encoding="utf-8")
                for line in content.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        if "=" in line:
                            k = line.split("=", 1)[0].strip()
                            present_keys.add(k)
            except Exception:
                pass
                
    missing = []
    for k in expected_keys:
        if k not in present_keys and k not in os.environ:
            missing.append(k)
            
    if missing:
        print(f"FAIL  vault-env  Missing expected secrets: {', '.join(missing)}")
        return False
        
    print("OK  vault-env  All expected API keys present")
    return True

def check_postgres():
    dsn = os.environ.get("POSTGRES_DSN") or os.environ.get("DATABASE_URL")
    if not dsn:
        # The DSN lives in the rule-035 vault layer, not the ambient
        # environment, so reading os.environ alone made this check report
        # "not set" on a machine whose vault does define it. A check that can
        # never fire is false assurance, not caution. load_env() lets a real
        # environment variable win over both .env layers (see delegate.py).
        sys.path.insert(0, str(REPO_ROOT / "src"))
        try:
            import delegate

            delegate.load_env()
        except Exception:
            pass
        finally:
            sys.path.pop(0)
        dsn = os.environ.get("POSTGRES_DSN") or os.environ.get("DATABASE_URL")
    if not dsn:
        print("WARN  postgres  POSTGRES_DSN not set in the environment or the vault — skipping")
        return True
        
    parsed = urlparse(dsn)
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    
    try:
        with socket.create_connection((host, port), timeout=2.0):
            pass
        print("OK  postgres  Postgres reachable")
        return True
    except Exception:
        print("WARN  postgres  Postgres not reachable — start it first: colima start")
        return True

def _load_skills_index():
    """Import src/skills_index.py under single module identity."""
    src_dir = str(REPO_ROOT / "src")
    added = False
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
        added = True
    try:
        import skills_index

        return skills_index
    finally:
        if added and sys.path and sys.path[0] == src_dir:
            sys.path.pop(0)


def _count_source_skill_files(installed_root: Path, constitution_skills_dir: Path) -> int:
    """Count all source skill files that skills_index.ingest() indexes."""
    si = _load_skills_index()
    count = 0
    if constitution_skills_dir.exists() and constitution_skills_dir.is_dir():
        count += sum(1 for md in constitution_skills_dir.glob("*.md") if md.is_file())
    for skill_md in si.get_installed_only_skills(installed_root, constitution_skills_dir):
        count += 1
        skill_dir = skill_md.parent
        ref_dir = skill_dir / "references"
        if ref_dir.exists() and ref_dir.is_dir():
            for ref_file in ref_dir.rglob("*.md"):
                if not ref_file.is_file():
                    continue
                rel_to_skill = ref_file.relative_to(skill_dir)
                if "fa" in rel_to_skill.parts or ref_file.name.endswith(".fa.md"):
                    continue
                count += 1
    return count


def check_installed_only_skills(
    installed_root: Path | None = None,
    constitution_skills_dir: Path | None = None,
) -> bool:
    """WARN listing skill names installed outside the constitution."""
    try:
        si = _load_skills_index()
        inst = installed_root if installed_root is not None else si.get_installed_skills_root()
        const_dir = (
            constitution_skills_dir
            if constitution_skills_dir is not None
            else REPO_ROOT / ".agent" / "constitution" / "skills"
        )
        installed_only = si.get_installed_only_skills(inst, const_dir)
    except Exception as e:
        print(f"WARN  skills-installed-only  Could not inspect skills: {e}")
        return True

    if installed_only:
        names = ", ".join(p.parent.name for p in installed_only)
        print(
            f"WARN  skills-installed-only  {len(installed_only)} installed-only "
            f"skill(s) not in constitution: {names}"
        )
        return True
    print("OK  skills-installed-only  No installed-only skills outside constitution")
    return True


def check_constitution_branch(constitution_dir: Path | None = None) -> bool:
    """WARN when constitution HEAD != main or local main is behind local origin/main.

    Local refs only — never runs git fetch or touches the network.
    """
    cdir = constitution_dir if constitution_dir is not None else REPO_ROOT / ".agent" / "constitution"
    if not cdir.exists():
        print(f"WARN  constitution-branch  Constitution dir not found: {cdir}")
        return True

    resolved = cdir.resolve()
    try:
        head_res = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as e:
        print(f"WARN  constitution-branch  Could not inspect constitution git HEAD: {e}")
        return True

    if head_res.returncode != 0:
        print(f"WARN  constitution-branch  Not a git repo: {resolved}")
        return True

    branch = head_res.stdout.strip()
    warnings: list[str] = []
    if branch != "main":
        warnings.append(f"HEAD is on '{branch}' (expected 'main')")

    try:
        behind_res = subprocess.run(
            ["git", "-C", str(resolved), "rev-list", "--count", "main..origin/main"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if behind_res.returncode == 0 and behind_res.stdout.strip().isdigit():
            behind = int(behind_res.stdout.strip())
            if behind > 0:
                warnings.append(f"local main is {behind} commit(s) behind local origin/main")
    except Exception:
        pass

    if warnings:
        print(f"WARN  constitution-branch  {'; '.join(warnings)}")
        return True
    print("OK  constitution-branch  Constitution is on main and not behind local origin/main")
    return True


def check_skills_index_sync(
    installed_root: Path | None = None,
    constitution_skills_dir: Path | None = None,
    dsn: str | None = None,
) -> bool:
    """FAIL when indexed skill docs != source skill files."""
    try:
        si = _load_skills_index()
        inst = installed_root if installed_root is not None else si.get_installed_skills_root()
        const_dir = (
            constitution_skills_dir
            if constitution_skills_dir is not None
            else REPO_ROOT / ".agent" / "constitution" / "skills"
        )
        source_count = _count_source_skill_files(inst, const_dir)
    except Exception as e:
        print(f"WARN  skills-index-sync  Could not count source skill files: {e}")
        return True

    actual_dsn = dsn or os.environ.get("POSTGRES_DSN") or os.environ.get("DATABASE_URL")
    if not actual_dsn:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        try:
            import delegate

            delegate.load_env()
        except Exception:
            pass
        finally:
            sys.path.pop(0)
        actual_dsn = os.environ.get("POSTGRES_DSN") or os.environ.get("DATABASE_URL")

    if not actual_dsn:
        print("WARN  skills-index-sync  POSTGRES_DSN not set — skipping")
        return True

    try:
        import psycopg

        with psycopg.connect(actual_dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM ingested_files WHERE collection = 'skills'")
                indexed_count = cur.fetchone()[0]
    except Exception:
        print("WARN  skills-index-sync  Postgres not reachable — skipping")
        return True

    if indexed_count != source_count:
        print(
            f"FAIL  skills-index-sync  Indexed skill docs ({indexed_count}) != "
            f"source skill files ({source_count})"
        )
        return False
    print(f"OK  skills-index-sync  Indexed skill docs match source skill files ({source_count})")
    return True


def _load_guard_metrics():
    """Import src/guard_metrics.py under single module identity."""
    src_dir = str(REPO_ROOT / "src")
    added = False
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
        added = True
    try:
        import guard_metrics

        return guard_metrics
    finally:
        if added and sys.path and sys.path[0] == src_dir:
            sys.path.pop(0)


def check_guard_metrics(log_path: Path | None = None, window_days: int = 7) -> bool:
    """Read-only guard fire-rate and fail-open check (T-978)."""
    try:
        gm = _load_guard_metrics()
        report = gm.aggregate_guard_events(log_path=log_path, window_days=window_days)
    except Exception as e:
        print(f"WARN  guard-metrics  Could not evaluate guard metrics: {e}")
        return True

    if not report["exists"]:
        print(f"WARN  guard-metrics  Log file not found: {report['log_path']} (no guard events recorded yet)")
        return True

    anomalies = report.get("anomalies") or []
    if anomalies:
        desc = "; ".join(f"{a['guard']}={a['detail']}" for a in anomalies)
        print(
            f"WARN  guard-metrics  {report['total_fail_open']} fail-open event(s) in last {window_days}d "
            f"({desc})"
        )
        return True

    corrupt = report.get("corrupt_lines", 0)
    if report["total_events"] == 0 and corrupt > 0:
        print(f"WARN  guard-metrics  0 valid events and {corrupt} corrupt line(s) in {report['log_path']}")
        return True

    suffix = f" ({corrupt} corrupt line(s) skipped)" if corrupt else ""
    print(
        f"OK  guard-metrics  {report['total_events']} event(s) across {len(report['guards'])} guard(s) "
        f"in last {window_days}d, 0 fail-open{suffix}"
    )
    return True


class CaptureOutput:
    def __init__(self):
        self.ok = 0
        self.warn = 0
        self.fail = 0
        
    def write(self, s):
        lines = s.splitlines()
        for line in lines:
            if line.startswith("OK "):
                self.ok += 1
            elif line.startswith("WARN "):
                self.warn += 1
            elif line.startswith("FAIL "):
                self.fail += 1
        sys.__stdout__.write(s)
        
    def flush(self):
        sys.__stdout__.flush()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fix", action="store_true", help="Fix automatically fixable issues")
    args = parser.parse_args()
    
    if args.fix:
        fix_mcp_registration()
        fix_sessionstart_rag_hook()
        
    cap = CaptureOutput()
    orig_stdout = sys.stdout
    sys.stdout = cap
    
    try:
        check_mcp_registration()
        check_mcp_registrations_audit()
        check_mcp_handshake()
        check_hooks_exist()
        check_hooks_sync(fix=args.fix)
        check_sessionstart_rag_hook()
        check_permissions_consistency()
        check_launchd()
        check_vault_env()
        check_postgres()
        check_installed_only_skills()
        check_constitution_branch()
        check_skills_index_sync()
        check_guard_metrics()
    finally:
        sys.stdout = orig_stdout
        
    print(f"\nSummary: {cap.ok} OK, {cap.warn} WARN, {cap.fail} FAIL")
    
    if cap.fail > 0:
        sys.exit(1)
    sys.exit(0)

if __name__ == "__main__":
    main()
