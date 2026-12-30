#!/usr/bin/env python3
"""hooks/agy/pre_tool_guard.py — Antigravity PreToolUse consolidated safety & routing guard.

Enforces full parity with the Claude Code + ai-router PreToolUse hook suite in a
single fast Python invocation per tool call:

  All tools:
    - Live context checkpoint (every 50k context tokens + right before git commit)

  write_file / edit_file:
    - workdir_guard: blocks WO/workspace leaks inside repo trees, manager WO
      misplacement under @-github/workspace/wo/, and cross-repo writes
    - delegate_nudge: blocks the FIRST >40-line code write/edit by a top-level
      strong model, steering it to delegate a Work Order to a weaker subagent
      (invoke_subagent Model="flash"/"flash_lite") or ai-router delegate_worker.
      Weaker subagents pass freely; 2nd attempt on the same file passes.

  call_mcp_tool (ai-router:delegate_worker|delegate_agent):
    - layer_guard: rule 085 Three-Layer Delegation — top-level strong model must
      dispatch through a weaker Layer-2 subagent (Model="flash"), not pull raw
      worker output directly into top-level context.

  read_file:
    - code_lookup_gate: blocks 1st raw read of large (>8KB) indexed repo files
      when ai-router:code_lookup wasn't called recently (2nd attempt passes).

  run_command:
    - block_ai_attribution: blocks git commit messages with Co-Authored-By /
      Generated with Claude|Gemini|Antigravity / robot emoji (rule 040).
    - worker_channel_nudge: blocks 1st direct `agy -p` / `codewhale exec`.
    - code_lookup_gate: blocks 1st raw cat/head/tail/sed -n/grep/rg/ag/find -name
      targeting an indexed git repo (2nd attempt passes).

Contract (Antigravity PreToolUse):
  allow: {} (exit 0)
  deny : {"decision": "deny", "reason": "..."} (exit 0)
  Fail-open on unexpected errors so a broken hook never halts real work.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

# ── Constants ────────────────────────────────────────────────────────────────
CHECKPOINT_STEP = 50_000
CHECKPOINT_DEST = common.VAULT / "_memory" / "handoffs" / "checkpoints"
CHECKPOINT_KEEP = 60

DELEGATE_LINE_THRESHOLD = 40
CODE_SUFFIXES = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".go", ".rs",
    ".java", ".kt", ".swift", ".c", ".cc", ".cpp", ".h", ".hpp", ".rb",
    ".php", ".sh", ".zsh", ".bash", ".sql", ".css", ".scss", ".vue",
    ".svelte", ".pl", ".lua", ".r",
}

LAYER_GUARD_LOG = common.VAULT / "_memory" / "logs" / "layer-guard.jsonl"
LAYER_GUARDED_MCP_TOOLS = {"delegate_worker", "delegate_agent"}

GATED_BASH_UTILS = {"cat", "head", "tail", "sed", "grep", "rg", "ag", "find"}

AI_ATTRIBUTION_PATTERNS = [
    (re.compile(r"co-authored-by\s*:", re.I), "Co-Authored-By trailer"),
    (re.compile(r"generated\s+with\s+\[?\s*(?:claude|gemini|antigravity|ai\b)", re.I), "'Generated with AI/Claude/Gemini'"),
    (re.compile(r"co-created\s+with\s+(?:claude|gemini|antigravity)", re.I), "'Co-created with AI'"),
    (re.compile("\U0001F916"), "robot emoji (U+1F916)"),
]
MESSAGE_FLAGS = {"-m", "--message"}
FILE_FLAGS = {"-F", "--file"}


# ── 1. Context Checkpoints (50k steps + pre-commit) ─────────────────────────
def _copy_checkpoint(transcript: Path, sid: str, label: str) -> bool:
    try:
        CHECKPOINT_DEST.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy(transcript, CHECKPOINT_DEST / f"{ts}_{label}_{sid}.jsonl")
        old = sorted(
            CHECKPOINT_DEST.glob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[CHECKPOINT_KEEP:]
        for f in old:
            f.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def maybe_checkpoint(payload: dict[str, Any], tool_name: str, args: dict[str, Any]) -> None:
    tp = common.get_transcript_path(payload)
    if not tp or not Path(tp).is_file():
        return
    transcript = Path(tp)
    sid = (common.get_conversation_id(payload) or "nosession")[:8]
    state = Path(tempfile.gettempdir()) / f"agy-ckpt-{sid}"
    state.mkdir(parents=True, exist_ok=True)

    # Forced checkpoint right before a git commit
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if "git commit" in cmd:
            marker = state / f"commit-{int(time.time() // 300)}"
            if not marker.exists():
                marker.touch()
                if _copy_checkpoint(transcript, sid, "precommit"):
                    common.queue_notice(payload, "💾 سشن ذخیره شد — چک‌پوینتِ پیش از کامیت", user_only=True)
            return

    tokens = common.get_context_tokens(tp)
    step = (tokens // CHECKPOINT_STEP) * CHECKPOINT_STEP
    if step < CHECKPOINT_STEP:
        return
    marker = state / str(step)
    if marker.exists():
        return
    marker.touch()
    if _copy_checkpoint(transcript, sid, f"{step // 1000}k"):
        common.queue_notice(payload, f"💾 سشن ذخیره شد در {step // 1000} هزار توکن", user_only=True)


# ── 2. Working-Dir & WO-Location Guard (write_file / edit_file) ─────────────
def check_workdir_guard(payload: dict[str, Any], target: str) -> str | None:
    if os.environ.get("WORKDIR_GUARD") == "off" or not target:
        return None
    norm_target = os.path.abspath(target)
    gh_root = str(common.GH_ROOT)
    vault_str = str(common.VAULT)

    # WO/workspace leak guard inside repo working trees (applies to EVERYONE)
    if norm_target.startswith(gh_root + os.sep):
        rel = norm_target[len(gh_root) + 1 :]
        parts = rel.split(os.sep)
        if (
            (len(parts) >= 2 and parts[1] == "workspace")
            or (len(parts) >= 3 and parts[1] == "wo" and parts[2].startswith("wo-") and parts[2].endswith(".md"))
            or (len(parts) >= 2 and parts[0] == "wo" and parts[1].startswith("wo-") and parts[1].endswith(".md"))
        ):
            common.log_guard_event("agy_workdir_guard", "block", "wo_or_workspace_leak", extra={"runtime": "agy"})
            return (
                f"⛔ نشت WO/workspace: «{norm_target}» داخل working-tree ِ مخزن است. "
                f"WOها، گزارش‌ها و فایل‌های workspace فقط در vault نوشته می‌شوند: "
                f"{vault_str}/<repo>/workspace/ (WO در …/workspace/wo/، نوت در …/workspace/inbox/). "
                "(کنارگذاشتن اضطراری: WORKDIR_GUARD=off)"
            )

    # Manager WO misplacement guard (D-029)
    wrong_mgr_wo = os.path.join(vault_str, "@-github", "workspace", "wo") + os.sep
    if norm_target.startswith(wrong_mgr_wo) and os.path.basename(norm_target).startswith("wo-") and norm_target.endswith(".md"):
        common.log_guard_event("agy_workdir_guard", "block", "manager_wo_misplaced", extra={"runtime": "agy"})
        return (
            f"⛔ مسیرِ غلطِ WO (D-029): «{norm_target}» زیرِ agent-projects/@-github/workspace/wo/ است. "
            f"مقصدِ درست طبق قانون ۰۷۰: {vault_str}/_memory/wo/wo-manager-NNNN-slug.md "
            "یا زیر agent-projects/<repo>/workspace/wo/ برای یک مخزن خاص. (کنارگذاشتن: WORKDIR_GUARD=off)"
        )

    # Cross-repo blast-radius check (manager-exempt)
    if os.environ.get("CLAUDE_AGENT_ROLE") == "manager" or os.environ.get("SU6I_AGENT_ROLE") == "manager":
        common.log_guard_event("agy_workdir_guard", "pass", "manager_exempt", extra={"runtime": "agy"})
        return None

    cwd = os.path.abspath(common.get_cwd(payload))
    if cwd == gh_root:
        return None

    if not norm_target.startswith(gh_root + os.sep):
        return None

    target_repo = norm_target[len(gh_root) + 1 :].split(os.sep, 1)[0]
    cur_root = common.find_git_root(cwd)
    cur_repo = ""
    if cur_root and cur_root.startswith(gh_root + os.sep):
        cur_repo = cur_root[len(gh_root) + 1 :].split(os.sep, 1)[0]

    if cur_repo and target_repo and target_repo != cur_repo:
        common.log_guard_event("agy_workdir_guard", "block", "cross_repo_write", extra={"runtime": "agy", "repo": target_repo})
        return (
            f"⛔ گیت working-dir: این اجنت در مخزن «{cur_repo}» است و اجازه‌ی نوشتن در مخزن «{target_repo}» را ندارد. "
            "کار cross-repo فقط از طریق مدیر یا یک WO به معمار آن مخزن انجام می‌شود "
            "(کنارگذاشتن: SU6I_AGENT_ROLE=manager یا WORKDIR_GUARD=off)."
        )
    common.log_guard_event("agy_workdir_guard", "pass", "same_repo", extra={"runtime": "agy", "repo": target_repo})
    return None


# ── 3. Delegation-First Nudge (write_file / edit_file) ──────────────────────
def _written_code_lines(tool_name: str, args: dict[str, Any]) -> int:
    if tool_name == "write_file":
        return len(str(args.get("Content") or "").splitlines())
    if tool_name == "edit_file":
        total = len(str(args.get("Replacement") or "").splitlines())
        edits = args.get("Edits")
        if isinstance(edits, list):
            for ed in edits:
                if isinstance(ed, dict):
                    total += len(str(ed.get("Replacement") or "").splitlines())
        return total
    return 0


def check_delegate_nudge(payload: dict[str, Any], tool_name: str, args: dict[str, Any], target: str) -> str | None:
    if os.environ.get("DELEGATE_NUDGE", "").strip().lower() == "off":
        return None
    if common.is_weaker_subagent(payload):
        return None
    if not target:
        return None
    p = Path(target)
    if p.suffix.lower() not in CODE_SUFFIXES:
        return None
    lower = target.lower()
    if "/scratchpad" in lower or "/scratch/" in lower or lower.startswith(tempfile.gettempdir().lower()):
        return None

    n = _written_code_lines(tool_name, args)
    if n <= DELEGATE_LINE_THRESHOLD:
        common.log_guard_event("agy_delegate_nudge", "pass", "under_threshold", extra={"runtime": "agy", "lines": n})
        return None

    cid = common.get_conversation_id(payload) or "nosession"
    state_dir = Path(tempfile.gettempdir()) / f"agy-delegate-nudge-{cid}"
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / hashlib.sha256(os.path.abspath(target).encode()).hexdigest()
    if marker.exists():
        common.log_guard_event("agy_delegate_nudge", "pass", "second_attempt", extra={"runtime": "agy", "lines": n})
        return None  # deliberate second attempt on the same file passes
    marker.touch()

    common.log_guard_event("agy_delegate_nudge", "block", "first_large_code_write", extra={"runtime": "agy", "lines": n})
    return (
        f"delegation-first (Cost Routing): this is a {n}-line code write to {target} — "
        "routine implementation belongs to a weaker subagent, not the top-level strong architect.\n\n"
        "Do this instead (Hybrid Delegation):\n"
        "  1) Write a concise Work Order (or pass exact target file paths + acceptance criteria + verify command).\n"
        '  2) Spawn a weaker subagent: invoke_subagent(TypeName="self", Model="Gemini Helium (Medium)", '
        'Role="WO Implementer", Prompt=...)\n'
        '     (use Model="Gemini Hydrogen (Low)" for small mechanical edits, or have the Helium subagent call '
        "ai-router delegate_worker when ledger/budget tracking or paid fallback is needed).\n"
        "  3) Review & run tests independently after the subagent reports back.\n\n"
        "If this code is genuinely architecture-critical and only the top-level architect may write it, "
        "state why in one line and retry the exact same call — the second attempt on this file will pass."
    )


# ── 4. Three-Layer Delegation Guard (call_mcp_tool) ─────────────────────────
def check_layer_guard(payload: dict[str, Any], args: dict[str, Any]) -> str | None:
    if os.environ.get("LAYER_GUARD", "").strip().lower() == "off":
        return None
    if args.get("ServerName") != "ai-router":
        return None
    mcp_tool = str(args.get("ToolName") or "")
    if mcp_tool not in LAYER_GUARDED_MCP_TOOLS:
        return None

    allowed = common.is_weaker_subagent(payload)
    try:
        LAYER_GUARD_LOG.parent.mkdir(parents=True, exist_ok=True)
        with LAYER_GUARD_LOG.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "runtime": "agy",
                        "tool": f"ai-router:{mcp_tool}",
                        "conversationId": common.get_conversation_id(payload),
                        "modelName": common.get_model_name(payload),
                        "cwd": common.get_cwd(payload),
                        "decision": "allow" if allowed else "deny",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception:
        pass

    if allowed:
        common.log_guard_event("agy_layer_guard", "pass", "weaker_subagent", extra={"runtime": "agy", "tool": f"ai-router:{mcp_tool}"})
        return None

    common.log_guard_event("agy_layer_guard", "block", "direct_top_level_call", extra={"runtime": "agy", "tool": f"ai-router:{mcp_tool}"})
    return (
        f"rule 085 §Three-Layer Delegation: a top-level strong session may not call ai-router:{mcp_tool} directly.\n\n"
        "Do this instead:\n"
        '  invoke_subagent(TypeName="self", Model="Gemini Helium (Medium)", Role="WO Dispatcher & Reviewer", Prompt="...")\n'
        "Let the weaker Helium subagent either implement the WO directly (Hybrid default) or dispatch "
        f"ai-router:{mcp_tool}, verify tests from a neutral CWD, and return only branch + SHA + test output."
    )


# ── 5. AI Attribution Blocker (run_command git commit) ──────────────────────
def _extract_commit_messages(command: str):
    try:
        tokens = shlex.split(command, comments=False)
    except ValueError:
        return
    try:
        git_at = tokens.index("git")
    except ValueError:
        return
    rest = tokens[git_at + 1 :]
    subcommands = [t for t in rest if not t.startswith("-")]
    if not subcommands or subcommands[0] != "commit":
        return

    reads_stdin = False
    for i, token in enumerate(rest):
        if token in MESSAGE_FLAGS and i + 1 < len(rest):
            yield rest[i + 1]
        elif token.startswith("-m") and len(token) > 2:
            yield token[2:]
        elif token.startswith("--message="):
            yield token.split("=", 1)[1]
        elif token in FILE_FLAGS and i + 1 < len(rest) and rest[i + 1] == "-":
            reads_stdin = True

    if reads_stdin:
        m = re.search(r"<<-?\s*'?([A-Za-z_][A-Za-z0-9_]*)'?\n(.*?)\n\1", command, re.DOTALL)
        if m:
            yield m.group(2)


def check_ai_attribution(command: str) -> str | None:
    if not command:
        return None
    msg = "\n".join(_extract_commit_messages(command))
    if not msg:
        return None
    hits = [label for pat, label in AI_ATTRIBUTION_PATTERNS if pat.search(msg)]
    if not hits:
        common.log_guard_event("agy_ai_attribution", "pass", "clean_commit_message", extra={"runtime": "agy"})
        return None
    common.log_guard_event("agy_ai_attribution", "block", "ai_attribution_detected", extra={"runtime": "agy", "hits": hits})
    return (
        f"BLOCKED: this git commit message contains AI attribution ({', '.join(hits)}).\n"
        'Constitution rule 040-git: "No AI co-authorship — ever."\n'
        "Rewrite the commit message without any Co-Authored-By trailer, 'Generated with' line, or robot emoji."
    )


# ── 6. Worker Channel Nudge (run_command direct agy -p / codewhale exec) ────
def check_worker_channel(payload: dict[str, Any], command: str) -> str | None:
    cmd = command.strip()
    if not cmd:
        return None
    is_agy_headless = (cmd.startswith("agy ") or cmd == "agy") and bool(
        re.search(r"(?:^|\s)(--print|-p|--prompt)(?:\s|$)", cmd)
    )
    is_codewhale = (cmd.startswith("codewhale ") or cmd == "codewhale") and bool(
        re.search(r"\bexec\b", cmd)
    )
    if not (is_agy_headless or is_codewhale):
        return None

    cid = common.get_conversation_id(payload) or "nosession"
    state_dir = Path(tempfile.gettempdir()) / f"agy-worker-nudge-{cid}"
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / hashlib.sha256(cmd.encode()).hexdigest()
    if marker.exists():
        common.log_guard_event("agy_worker_channel_nudge", "pass", "second_attempt", extra={"runtime": "agy"})
        return None
    marker.touch()

    common.log_guard_event("agy_worker_channel_nudge", "block", "direct_headless_worker", extra={"runtime": "agy"})
    return (
        "router-only workers: you are launching a headless worker directly via run_command. "
        'Use invoke_subagent(TypeName="self", Model="Gemini Helium (Medium)", ...) or route through ai-router '
        "delegate_worker/delegate_agent so accounting & budget caps apply. "
        "If this direct launch is genuinely necessary, state why in one line and retry — the second attempt will pass."
    )


# ── 7. Code-Lookup RAG Gate (read_file & run_command) ───────────────────────
def _repo_has_chunks(repo_name: str | None) -> bool:
    if not repo_name:
        return False
    try:
        import psycopg
    except ImportError as exc:
        common.log_guard_event("agy_code_lookup_gate", "fail_open", "psycopg_import_error", error=exc, extra={"runtime": "agy", "repo": repo_name})
        return False
    try:
        src_dir = str(common.REPO_ROOT / "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        from delegate import load_env

        load_env()
        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            return False
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM code_chunks WHERE repo = %s LIMIT 1", (repo_name,))
                return cur.fetchone() is not None
    except Exception as exc:
        common.log_guard_event("agy_code_lookup_gate", "fail_open", "repo_chunks_query_failed", error=exc, extra={"runtime": "agy", "repo": repo_name})
        return False


def _bash_gate_target(command: str) -> str | None:
    if "<<" in command:
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    if not tokens:
        return None
    first_seg = []
    for tok in tokens:
        if tok in ("|", "&&", "||", ";", "&"):
            break
        first_seg.append(tok)
    if not first_seg:
        return None
    util = os.path.basename(first_seg[0])
    if util not in GATED_BASH_UTILS:
        return None
    args = first_seg[1:]
    if util == "find":
        if not any(a in ("-name", "-iname") for a in args):
            return None
        pos = [a for a in args if not a.startswith("-")]
        return pos[0] if pos else None
    if util == "sed" and not any(a == "-n" or a.startswith("-n") for a in args):
        return None
    pos = [a for a in args if not a.startswith("-")]
    return pos[-1] if pos else None


def _log_lookup_decision(repo: str | None, tool: str, target: str, decision: str) -> None:
    try:
        log_path = os.environ.get("AI_ROUTER_LOOKUP_GATE_LOG") or str(
            Path(tempfile.gettempdir()) / "code-lookup-gate.log"
        )
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"runtime": "agy", "repo": repo, "tool": tool, "target": target, "decision": decision}) + "\n")
    except Exception:
        pass


def check_code_lookup_read(payload: dict[str, Any], args: dict[str, Any]) -> str | None:
    if os.environ.get("AI_ROUTER_LOOKUP_GATE", "").strip().lower() == "off":
        return None
    file_path = str(args.get("Path") or "")
    if not file_path:
        return None
    try:
        size = os.path.getsize(file_path)
    except OSError:
        return None
    try:
        threshold = int(os.environ.get("AI_ROUTER_CODE_LOOKUP_GATE_MAX_BYTES", "8192"))
    except ValueError:
        threshold = 8192
    if size <= threshold:
        return None

    repo_name = common.find_repo_name(file_path)
    if not repo_name:
        return None

    try:
        recent_n = int(os.environ.get("AI_ROUTER_CODE_LOOKUP_GATE_RECENT_N", "10"))
    except ValueError:
        recent_n = 10

    tp = common.get_transcript_path(payload)
    try:
        is_recent_write, has_recent_lookup = common.parse_recent_tools(tp, file_path, recent_n)
    except Exception as exc:
        common.log_guard_event("agy_code_lookup_gate", "fail_open", "transcript_parse_failed", error=exc, extra={"runtime": "agy", "tool": "read_file", "repo": repo_name})
        return None
    if is_recent_write or has_recent_lookup:
        common.log_guard_event(
            "agy_code_lookup_gate",
            "pass",
            "recently_written" if is_recent_write else "recent_code_lookup",
            extra={"runtime": "agy", "tool": "read_file", "repo": repo_name},
        )
        return None

    if not _repo_has_chunks(repo_name):
        _log_lookup_decision(repo_name, "read_file", file_path, "pass-empty-index")
        common.log_guard_event("agy_code_lookup_gate", "pass", "empty_index", extra={"runtime": "agy", "tool": "read_file", "repo": repo_name})
        return None

    cid = common.get_conversation_id(payload) or "nosession"
    state_dir = Path(tempfile.gettempdir()) / f"agy-code-lookup-gate-{cid}"
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / hashlib.sha256(os.path.abspath(file_path).encode()).hexdigest()
    if marker.exists():
        _log_lookup_decision(repo_name, "read_file", file_path, "pass-second-attempt")
        common.log_guard_event("agy_code_lookup_gate", "pass", "second_attempt", extra={"runtime": "agy", "tool": "read_file", "repo": repo_name})
        return None
    marker.touch()

    _log_lookup_decision(repo_name, "read_file", file_path, "block")
    common.log_guard_event("agy_code_lookup_gate", "block", "missing_code_lookup", extra={"runtime": "agy", "tool": "read_file", "repo": repo_name})
    path_hint = os.path.dirname(file_path) or "."
    return (
        f"code_lookup gate: {file_path} is {size} bytes (over the {threshold}-byte threshold) "
        f"and ai-router:code_lookup has not been called in the last {recent_n} tool calls.\n"
        f'Call call_mcp_tool(ServerName="ai-router", ToolName="code_lookup", '
        f'Arguments={{"query": "<what you need>", "repo": "{repo_name}", "path_prefix": "{path_hint}"}}) first '
        "— it returns only the relevant chunks instead of dumping the whole file. "
        f"If you deliberately need the raw file, retry this exact read_file — the second attempt on {file_path} will pass."
    )


def check_code_lookup_bash(payload: dict[str, Any], command: str) -> str | None:
    if os.environ.get("AI_ROUTER_LOOKUP_GATE", "").strip().lower() == "off":
        return None
    target = _bash_gate_target(command)
    if not target:
        return None

    cwd = common.get_cwd(payload)
    abs_target = target if os.path.isabs(target) else os.path.normpath(os.path.join(cwd, target))
    repo_name = common.find_repo_name(os.path.join(abs_target, "probe"))
    if not repo_name:
        return None

    try:
        recent_n = int(os.environ.get("AI_ROUTER_CODE_LOOKUP_GATE_RECENT_N", "10"))
    except ValueError:
        recent_n = 10

    tp = common.get_transcript_path(payload)
    try:
        is_recent_write, has_recent_lookup = common.parse_recent_tools(tp, abs_target, recent_n)
    except Exception as exc:
        common.log_guard_event("agy_code_lookup_gate", "fail_open", "transcript_parse_failed", error=exc, extra={"runtime": "agy", "tool": "run_command", "repo": repo_name})
        return None
    if is_recent_write or has_recent_lookup:
        common.log_guard_event(
            "agy_code_lookup_gate",
            "pass",
            "recently_written" if is_recent_write else "recent_code_lookup",
            extra={"runtime": "agy", "tool": "run_command", "repo": repo_name},
        )
        return None

    if not _repo_has_chunks(repo_name):
        _log_lookup_decision(repo_name, "run_command", command, "pass-empty-index")
        common.log_guard_event("agy_code_lookup_gate", "pass", "empty_index", extra={"runtime": "agy", "tool": "run_command", "repo": repo_name})
        return None

    cid = common.get_conversation_id(payload) or "nosession"
    state_dir = Path(tempfile.gettempdir()) / f"agy-code-lookup-gate-{cid}"
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / hashlib.sha256(("run_command:" + command).encode()).hexdigest()
    if marker.exists():
        _log_lookup_decision(repo_name, "run_command", command, "pass-second-attempt")
        common.log_guard_event("agy_code_lookup_gate", "pass", "second_attempt", extra={"runtime": "agy", "tool": "run_command", "repo": repo_name})
        return None
    marker.touch()

    _log_lookup_decision(repo_name, "run_command", command, "block")
    common.log_guard_event("agy_code_lookup_gate", "block", "missing_code_lookup", extra={"runtime": "agy", "tool": "run_command", "repo": repo_name})
    return (
        f"code_lookup gate: this command reads/searches {abs_target} directly "
        f"and ai-router:code_lookup has not been called in the last {recent_n} tool calls.\n"
        f'Call call_mcp_tool(ServerName="ai-router", ToolName="code_lookup", '
        f'Arguments={{"query": "<what you need>", "repo": "{repo_name}"}}) first. '
        "If you deliberately need the raw shell command, retry it — the second attempt will pass."
    )


def evaluate(payload: dict[str, Any]) -> str | None:
    tool_name, args = common.get_tool_call(payload)
    maybe_checkpoint(payload, tool_name, args)

    if tool_name in ("write_file", "edit_file"):
        target = str(args.get("Path") or "")
        reason = check_workdir_guard(payload, target)
        if reason:
            return reason
        return check_delegate_nudge(payload, tool_name, args, target)

    if tool_name == "call_mcp_tool":
        return check_layer_guard(payload, args)

    if tool_name == "read_file":
        return check_code_lookup_read(payload, args)

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        for checker in (
            lambda: check_ai_attribution(cmd),
            lambda: check_worker_channel(payload, cmd),
            lambda: check_code_lookup_bash(payload, cmd),
        ):
            reason = checker()
            if reason:
                return reason

    return None


def main() -> None:
    payload = common.read_payload()
    reason = evaluate(payload)
    if reason:
        common.emit_pre_tool_deny(reason)
    else:
        common.emit_empty()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        common.log_guard_event("agy_pre_tool_guard", "fail_open", "unhandled_exception", error=exc, extra={"runtime": "agy"})
        common.emit_empty()
    sys.exit(0)
