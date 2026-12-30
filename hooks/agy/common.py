#!/usr/bin/env python3
"""hooks/agy/common.py — shared helpers for Antigravity (agy) lifecycle hooks.

Antigravity hooks use camelCase JSON payloads on stdin and strict protojson
schemas on stdout (unknown keys cause deserialization to fail open). All
scripts under hooks/agy/ share this module for payload normalization,
transcript parsing, notice queuing, repo slug resolution, and protojson output.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

VAULT = Path.home() / ".local" / "share" / "agent-projects"
GH_ROOT = Path.home() / "@-github"
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

_HOOKS_DIR = str(Path(__file__).resolve().parent.parent)
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)
try:
    from guard_log import log_guard_event
except Exception:
    def log_guard_event(*_args: Any, **_kwargs: Any) -> None:
        pass

TRANSCRIPT_TAIL_BYTES = 1_000_000

WEAKER_MODEL_TOKENS = ("helium", "hydrogen", "flash", "lite", "mini", "haiku", "sonnet")
SUBAGENT_MARKER_KEYS = (
    "subagent_type",
    "agent_type",
    "parent_session_id",
    "parentConversationId",
    "agent_id",
)

EDIT_TOOL_NAMES = {"write_file", "edit_file", "Write", "Edit", "NotebookEdit"}
CMD_TOOL_NAMES = {"run_command", "Bash", "Command", "bash"}
GIT_MUTATION_RE = re.compile(r"\bgit\s+(commit|merge|push|rebase)\b")

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]+"),
    re.compile(r"(?i)\b(api[_-]?key|secret|password|token)\b\s*[:=]\s*\S+"),
]

_META_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)
_USER_REQ_TAG_RE = re.compile(r"</?USER_REQUEST>")


def read_payload() -> dict[str, Any]:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log_guard_event("agy_common", "fail_open", "invalid_stdin_json", error=exc, extra={"runtime": "agy"})
        return {}


def get_cwd(payload: dict[str, Any]) -> str:
    cwd = payload.get("cwd") or ""
    if not cwd:
        ws = payload.get("workspacePaths") or []
        if isinstance(ws, list) and ws:
            cwd = ws[0] or ""
    return str(cwd or os.getcwd())


def get_conversation_id(payload: dict[str, Any]) -> str:
    return str(payload.get("conversationId") or payload.get("session_id") or "")


def get_transcript_path(payload: dict[str, Any]) -> str:
    return str(payload.get("transcriptPath") or payload.get("transcript_path") or "")


def get_artifact_dir(payload: dict[str, Any]) -> str:
    return str(payload.get("artifactDirectoryPath") or "")


def get_model_name(payload: dict[str, Any]) -> str:
    return str(payload.get("modelName") or "")


def get_tool_call(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tc = payload.get("toolCall")
    if isinstance(tc, dict):
        name = str(tc.get("name") or "")
        args = tc.get("args")
        return name, args if isinstance(args, dict) else {}
    name = str(payload.get("tool_name") or "")
    args = payload.get("tool_input")
    return name, args if isinstance(args, dict) else {}


def is_weaker_subagent(payload: dict[str, Any]) -> bool:
    """True when the current caller is a delegated weaker/Layer-2 worker."""
    if os.environ.get("SU6I_LAYER2") == "1" or os.environ.get("SU6I_SUBAGENT") == "1":
        return True
    if any(payload.get(k) for k in SUBAGENT_MARKER_KEYS):
        return True
    model = get_model_name(payload).lower()
    if model:
        tokens = set(re.split(r"[^a-z0-9]+", model))
        if tokens & set(WEAKER_MODEL_TOKENS):
            return True
    return False


def unquote_arg(value: Any) -> Any:
    """Antigravity transcript tool_calls[].args often wrap strings as JSON literals."""
    if isinstance(value, str) and len(value) >= 2:
        if (value[0] == '"' and value[-1] == '"') or (value[0] in "[{" and value[-1] in "]}"):
            try:
                return json.loads(value)
            except Exception:
                return value
    return value


def find_git_root(path: str) -> str | None:
    d = os.path.abspath(path)
    if not os.path.isdir(d):
        d = os.path.dirname(d)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def find_repo_name(path: str) -> str | None:
    root = find_git_root(path)
    return os.path.basename(root) if root else None


def repo_slug(cwd: str) -> str:
    norm_cwd = os.path.abspath(cwd)
    vault_str = str(VAULT)
    if norm_cwd.startswith(vault_str + os.sep):
        rel = norm_cwd[len(vault_str) + 1 :]
        return rel.split(os.sep, 1)[0].lower()

    try:
        proc = subprocess.run(
            ["git", "-C", norm_cwd, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            slug = proc.stdout.strip().rstrip("/").split("/")[-1]
            if slug.endswith(".git"):
                slug = slug[:-4]
            if slug:
                return slug.lower()
    except Exception:
        pass

    root = find_git_root(norm_cwd)
    if root:
        return os.path.basename(root).lower()
    return os.path.basename(norm_cwd.rstrip(os.sep)).lower()


def is_registered_project(slug: str, git_root: str | None) -> bool:
    """Gate vault writes (rule 035) to registered projects or repos under @-github."""
    if not slug:
        return False
    registry = VAULT / "_memory" / "REGISTRY.md"
    if registry.is_file():
        try:
            for line in registry.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split("|")
                if len(parts) > 2 and parts[1].strip().lower() == slug.lower():
                    return True
        except Exception:
            pass
    if git_root:
        try:
            gh = str(GH_ROOT.resolve())
            if os.path.abspath(git_root).startswith(gh + os.sep):
                return True
        except Exception:
            pass
    return False


def scrub_secrets(text: str) -> str:
    for pat in SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text


def strip_user_wrappers(text: str) -> str:
    cleaned = _META_BLOCK_RE.sub("", text)
    cleaned = _USER_REQ_TAG_RE.sub("", cleaned)
    return cleaned.strip()


def read_tail_text(path: str, tail_bytes: int = TRANSCRIPT_TAIL_BYTES) -> str:
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        if size > tail_bytes:
            fh.seek(-tail_bytes, os.SEEK_END)
            fh.readline()
        data = fh.read()
    return data.decode("utf-8", errors="replace")


def get_context_tokens(transcript_path: str) -> int:
    """Estimate current context size from the latest model step in transcript."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return 0
    try:
        lines = read_tail_text(transcript_path, tail_bytes=500_000).splitlines()
    except Exception as exc:
        log_guard_event("agy_common", "fail_open", "transcript_read_failed", error=exc, extra={"runtime": "agy"})
        return 0
    for line in reversed(lines[-200:]):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        # Antigravity PLANNER_RESPONSE format
        if "input_tokens" in rec or "cache_read_tokens" in rec:
            val = int(rec.get("input_tokens") or 0) + int(rec.get("cache_read_tokens") or 0)
            if val > 0:
                return val
        # Claude Code fallback
        usage = (rec.get("message") or {}).get("usage")
        if isinstance(usage, dict):
            val = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
            if val > 0:
                return val
    return 0


def parse_recent_tools(
    transcript_path: str,
    target_file_path: str,
    recent_n: int,
    tail_bytes: int = TRANSCRIPT_TAIL_BYTES,
) -> tuple[bool, bool]:
    """Return (is_recently_written, has_recent_code_lookup) from agy or Claude transcript."""
    if not transcript_path or not os.path.isfile(transcript_path):
        raise ValueError("No transcript path provided")

    norm_target = os.path.normpath(target_file_path) if target_file_path else ""
    tool_events: list[tuple[str, dict[str, Any]]] = []
    is_recently_written = False
    total_lines = 0
    parsed_lines = 0

    for line in read_tail_text(transcript_path, tail_bytes).splitlines():
        line = line.strip()
        if not line:
            continue
        total_lines += 1
        try:
            obj = json.loads(line)
        except Exception:
            continue
        parsed_lines += 1

        # Antigravity format: PLANNER_RESPONSE with tool_calls list
        if obj.get("type") == "PLANNER_RESPONSE":
            for tc in obj.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                raw_args = tc.get("args") or {}
                args = (
                    {k: unquote_arg(v) for k, v in raw_args.items()}
                    if isinstance(raw_args, dict)
                    else {}
                )
                tool_events.append((name, args))
                if name in EDIT_TOOL_NAMES and norm_target:
                    p = str(args.get("Path") or args.get("file_path") or "")
                    if p and os.path.normpath(p) == norm_target:
                        is_recently_written = True
            continue

        # Claude Code fallback
        if obj.get("type") == "assistant":
            for block in (obj.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    inp = block.get("input") or {}
                    tool_events.append((name, inp if isinstance(inp, dict) else {}))
                    if name in EDIT_TOOL_NAMES and norm_target:
                        p = str((inp or {}).get("file_path") or "")
                        if p and os.path.normpath(p) == norm_target:
                            is_recently_written = True

    if total_lines > 0 and parsed_lines == 0:
        raise ValueError(f"transcript unparseable: {transcript_path}")

    has_recent_code_lookup = False
    recent = tool_events[-recent_n:] if recent_n > 0 else []
    for name, args in recent:
        if name == "mcp__ai-router__code_lookup" or name == "code_lookup":
            has_recent_code_lookup = True
            break
        if name == "call_mcp_tool":
            if args.get("ServerName") == "ai-router" and args.get("ToolName") == "code_lookup":
                has_recent_code_lookup = True
                break

    return is_recently_written, has_recent_code_lookup


def extract_conversation_text(
    transcript_path: str,
    start_offset: int = 0,
    budget: int = 20_000,
) -> tuple[str, int, bool]:
    """Extract condensed (text, user_turns, has_edits) from agy or Claude transcript."""
    lines_out: list[str] = []
    user_turns = 0
    has_edits = False
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="ignore") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue

                rec_type = obj.get("type")
                # Antigravity format
                if rec_type == "USER_INPUT":
                    txt = strip_user_wrappers(str(obj.get("content") or ""))
                    if txt:
                        user_turns += 1
                        lines_out.append(f"USER: {txt}")
                    continue

                if rec_type == "PLANNER_RESPONSE":
                    txt = str(obj.get("content") or obj.get("response") or "").strip()
                    if txt:
                        lines_out.append(f"ASSISTANT: {txt}")
                    for tc in obj.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        name = str(tc.get("name") or "")
                        raw_args = tc.get("args") or {}
                        if name in EDIT_TOOL_NAMES:
                            has_edits = True
                        elif name in CMD_TOOL_NAMES and isinstance(raw_args, dict):
                            cmd = str(unquote_arg(raw_args.get("CommandLine") or raw_args.get("command") or ""))
                            if GIT_MUTATION_RE.search(cmd):
                                has_edits = True
                    continue

                # Claude Code fallback
                if rec_type in ("user", "assistant"):
                    msg = obj.get("message") or {}
                    content = msg.get("content")
                    role = str(msg.get("role", rec_type)).upper()
                    if isinstance(content, str) and content.strip():
                        if role == "USER" and not obj.get("isMeta"):
                            user_turns += 1
                        lines_out.append(f"{role}: {content.strip()}")
                    elif isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            btype = block.get("type")
                            if btype == "text" and (block.get("text") or "").strip():
                                lines_out.append(f"{role}: {block['text'].strip()}")
                            elif btype == "tool_use":
                                name = str(block.get("name") or "")
                                if name in EDIT_TOOL_NAMES:
                                    has_edits = True
                                elif name in CMD_TOOL_NAMES:
                                    cmd = str((block.get("input") or {}).get("command") or "")
                                    if GIT_MUTATION_RE.search(cmd):
                                        has_edits = True
    except OSError:
        return "", 0, False

    text = "\n".join(lines_out)
    if len(text) > budget:
        half = budget // 2
        text = text[:half] + "\n...[truncated]...\n" + text[-half:]
    return scrub_secrets(text), user_turns, has_edits


def extract_assistant_messages(transcript_path: str, tail_bytes: int = 1_000_000) -> list[str]:
    """Return ordered list of non-empty assistant prose messages from transcript."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return []
    messages: list[str] = []
    try:
        lines = read_tail_text(transcript_path, tail_bytes).splitlines()
    except Exception:
        return []
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if obj.get("type") == "PLANNER_RESPONSE":
            txt = str(obj.get("content") or obj.get("response") or "").strip()
            if txt:
                messages.append(txt)
        elif obj.get("type") == "assistant":
            content = (obj.get("message") or {}).get("content")
            if isinstance(content, str) and content.strip():
                messages.append(content.strip())
            elif isinstance(content, list):
                parts = [
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                joined = "\n".join(p for p in parts if p).strip()
                if joined:
                    messages.append(joined)
    return messages


def notices_path(payload: dict[str, Any]) -> Path:
    art = get_artifact_dir(payload)
    if art:
        p = Path(art) / "scratch" / ".agy_hook_notices.jsonl"
    else:
        cid = get_conversation_id(payload) or "nosession"
        p = Path(tempfile.gettempdir()) / f"agy-notices-{cid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def queue_notice(payload: dict[str, Any], text: str, user_only: bool = True) -> None:
    if not text.strip():
        return
    try:
        p = notices_path(payload)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"text": text, "user_only": bool(user_only)}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def drain_notices(payload: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        p = notices_path(payload)
        if not p.is_file():
            return []
        raw = p.read_text(encoding="utf-8", errors="replace")
        p.unlink(missing_ok=True)
        out: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict) and item.get("text"):
                    out.append(item)
            except Exception:
                continue
        return out
    except Exception:
        return []


def emit_json(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def emit_pre_tool_deny(reason: str) -> None:
    emit_json({"decision": "deny", "reason": reason})


def emit_stop_continue(reason: str) -> None:
    emit_json({"decision": "continue", "reason": reason})


def emit_inject_steps(steps: list[dict[str, Any]]) -> None:
    if steps:
        emit_json({"injectSteps": steps})
    else:
        emit_json({})


def emit_empty() -> None:
    emit_json({})
