#!/usr/bin/env python3
"""hooks/agy/session_start.py — Antigravity SessionStart continuity hook.

Automatically injects:
  1. Current & previous raw transcript paths
  2. Auto-loaded HANDOFF.md & latest tail of SESSION.md
  3. Open _memory/TODO.md items for this repo
  4. Pending workspace/inbox/ notes
  5. ai-router RAG continuity brief (via session_start_brief.py, best-effort)
  6. id_alloc drift warning (if any)

Contract (Antigravity SessionStart):
  stdout: {"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]} or {}
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

HANDOFF_CAP = 2600
SESSION_CAP = 1600
TODO_CAP = 1000
INBOX_CAP = 500
RAG_CAP = 1600
TOTAL_CAP = 7200

AI_ROUTER_BRIEF = common.REPO_ROOT / "hooks" / "session_start_brief.py"
VENV_PYTHON = common.REPO_ROOT / ".venv" / "bin" / "python"


def _read_newest(paths: list[Path]) -> tuple[Path | None, str]:
    existing = [p for p in paths if p.is_file()]
    if not existing:
        return None, ""
    newest = max(existing, key=lambda p: p.stat().st_mtime)
    try:
        return newest, newest.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return None, ""


def _todo_open_items(slug: str) -> str:
    todo_path = common.VAULT / "_memory" / "TODO.md"
    if not todo_path.is_file():
        return ""
    try:
        lines = todo_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""

    collected: list[str] = []
    in_section = False
    keep_cont = False
    for line in lines:
        if line.lower().strip() == f"## {slug}":
            in_section = True
            continue
        if in_section and re.match(r"^##\s+", line):
            break
        if in_section:
            if re.match(r"^\s*-\s*\[[ ~]\]", line):
                collected.append(line)
                keep_cont = True
            elif keep_cont and line.startswith((" ", "\t")) and line.strip():
                collected.append(line)
            else:
                keep_cont = False

    if not collected:
        return ""
    return f"## Open TODO items ({slug})\n" + "\n".join(collected)[:TODO_CAP]


def _inbox_block(slug: str) -> str:
    inbox_dir = common.VAULT / slug / "workspace" / "inbox"
    if not inbox_dir.is_dir():
        return ""
    try:
        names = sorted(
            p.name for p in inbox_dir.iterdir()
            if p.is_file() and not p.name.startswith(".")
        )
    except Exception:
        return ""
    if not names:
        return ""
    listing = ", ".join(names[:10])
    msg = (
        f"## Pending Inbox Notes ({inbox_dir})\n"
        f"{listing}\n"
        "Announce and triage these notes in this session."
    )
    return msg[:INBOX_CAP]


def _previous_transcript_line(transcript_path: str) -> str:
    if not transcript_path:
        return ""
    try:
        tp = Path(transcript_path)
        # Layout: ~/.gemini/antigravity-cli/brain/<conv-id>/.system_generated/logs/transcript_full.jsonl
        brain_dir = tp.parent.parent.parent.parent
        if brain_dir.name != "brain" or not brain_dir.is_dir():
            return ""
        cur_conv = tp.parent.parent.parent.name
        candidates: list[Path] = []
        for entry in brain_dir.iterdir():
            if not entry.is_dir() or entry.name == cur_conv:
                continue
            cand = entry / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.is_file():
                candidates.append(cand)
        if not candidates:
            return ""
        prev = max(candidates, key=lambda p: p.stat().st_mtime)
        when = dt.datetime.fromtimestamp(prev.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        return f"Previous transcript: {prev} ({when})"
    except Exception:
        return ""


def _rag_brief(cwd: str, transcript_path: str) -> str:
    if not AI_ROUTER_BRIEF.is_file():
        return ""
    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    payload = json.dumps({"cwd": cwd, "transcript_path": transcript_path})
    try:
        proc = subprocess.run(
            [py, str(AI_ROUTER_BRIEF)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=6,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip())
            ctx = (
                parsed.get("hookSpecificOutput", {})
                .get("additionalContext", "")
                .strip()
            )
            if ctx and "Fallback sources" in ctx:
                return ctx[:RAG_CAP]
            return ctx[:RAG_CAP]
    except Exception as exc:
        common.log_guard_event("agy_session_start", "fail_open", "rag_brief_failed", error=exc, extra={"runtime": "agy"})
    return ""


def _id_alloc_warning() -> str:
    src_dir = str(common.REPO_ROOT / "src")
    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    env = os.environ.copy()
    env["PYTHONPATH"] = src_dir
    try:
        res = subprocess.run(
            [py, "-m", "id_alloc", "check"],
            cwd=src_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=4,
        )
        if res.returncode != 0 and res.stdout.strip():
            return f"## ID Allocator Warning\n{res.stdout.strip()[:400]}"
    except Exception as exc:
        common.log_guard_event("agy_session_start", "fail_open", "id_alloc_check_failed", error=exc, extra={"runtime": "agy"})
    return ""


def build_context(cwd: str, transcript_path: str) -> str:
    slug = common.repo_slug(cwd)
    proj_dir = common.VAULT / slug
    blocks: list[str] = []

    handoff_path, handoff_txt = _read_newest([
        proj_dir / "sessions" / "HANDOFF.md",
        proj_dir / "workspace" / "HANDOFF.md",
        Path(cwd) / "HANDOFF.md",
    ])
    if handoff_path and handoff_txt:
        trimmed = handoff_txt[:HANDOFF_CAP]
        if len(handoff_txt) > HANDOFF_CAP:
            trimmed += f"\n... (truncated; full file: {handoff_path})"
        blocks.append(f"## Auto-Loaded Handoff ({handoff_path})\n{trimmed}")

    session_path, session_txt = _read_newest([
        proj_dir / "workspace" / "SESSION.md",
        proj_dir / "sessions" / "SESSION.md",
    ])
    if session_path and session_txt:
        tail = session_txt[-SESSION_CAP:]
        if len(session_txt) > SESSION_CAP:
            tail = f"... (showing latest tail of {session_path})\n" + tail
        blocks.append(f"## Auto-Loaded Session Log ({session_path})\n{tail}")

    todo_txt = _todo_open_items(slug)
    if todo_txt:
        blocks.append(todo_txt)

    inbox_txt = _inbox_block(slug)
    if inbox_txt:
        blocks.append(inbox_txt)

    rag_txt = _rag_brief(cwd, transcript_path)
    if rag_txt and "(RAG returned no usable continuity chunks)" not in rag_txt:
        # Avoid duplicating TODO/Inbox headers if RAG only returned legacy pointer
        if "Session continuity (rule 050):" not in rag_txt or (not handoff_txt and not session_txt):
            blocks.append(f"## RAG Continuity Brief\n{rag_txt}")

    id_warn = _id_alloc_warning()
    if id_warn:
        blocks.append(id_warn)

    if not blocks:
        return ""

    header_lines = [
        f"[SessionStart Auto-Continuity for `{slug}`]",
        "Loaded automatically before the first turn. Use this context directly without asking the user to paste HANDOFF.md or SESSION.md.",
    ]
    if transcript_path:
        header_lines.append(f"Current transcript: {transcript_path}")
    prev_line = _previous_transcript_line(transcript_path)
    if prev_line:
        header_lines.append(prev_line)

    full = "\n".join(header_lines) + "\n\n" + "\n\n".join(blocks)
    return full[:TOTAL_CAP]


def main() -> None:
    payload = common.read_payload()
    cwd = common.get_cwd(payload)
    transcript_path = common.get_transcript_path(payload)
    try:
        ctx = build_context(cwd, transcript_path)
    except Exception as exc:
        common.log_guard_event("agy_session_start", "fail_open", "build_context_failed", error=exc, extra={"runtime": "agy"})
        ctx = ""

    if ctx:
        common.emit_inject_steps([{"systemMessage": {"systemMessage": ctx}}])
    else:
        common.emit_empty()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        common.log_guard_event("agy_session_start", "fail_open", "unhandled_exception", error=exc, extra={"runtime": "agy"})
        common.emit_empty()
    sys.exit(0)
