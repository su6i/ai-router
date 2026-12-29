#!/usr/bin/env python3
"""hooks/agy/session_digest_worker.py — detached $0 session digest summarizer.

Launched in the background by post_tool_ops.py (50k token step or git commit)
and stop_ops.py (end-of-turn backstop when SESSION.md wasn't curated).

Guarantees:
  - Mutual exclusion via fcntl.flock so overlapping triggers never double-append.
  - Per-transcript byte offset tracking so only the new span is summarized.
  - Script-verified Git facts (model never invents branches/commits/tests).
  - Resolves the $0 summarizer model dynamically (default: gemini-4-hydrogen-low)
    via ai-router's delegate.resolve_model; falls back to raw verbatim tail if
    `agy` is unavailable so knowledge is NEVER silently dropped.
  - Triggers instant RAG ingest (`src/rag_ingest.py --receipt`) on SESSION.md
    right after appending so the next session's RAG sees it immediately.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

OFFSETS_PATH = Path.home() / ".gemini" / "config" / "hooks" / ".digest-offsets.json"
LOCK_PATH = Path.home() / ".gemini" / "config" / "hooks" / ".digest.lock"
VENV_PYTHON = common.REPO_ROOT / ".venv" / "bin" / "python"
MIN_DELTA_BYTES = 2000
MIN_USER_TURNS = 2


def _git_facts(cwd: str) -> str:
    try:
        chk = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=3,
        )
        if chk.returncode != 0:
            return "Not a git repository."
        branch = subprocess.run(
            ["git", "-C", cwd, "branch", "--show-current"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip() or "detached"
        last_commit = subprocess.run(
            ["git", "-C", cwd, "log", "-1", "--format=%h %s"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
        porcelain = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True, text=True, timeout=3,
        ).stdout.splitlines()
        dirty = len(porcelain)

        ahead_lines: list[str] = []
        branches = subprocess.run(
            ["git", "-C", cwd, "branch", "--format=%(refname:short)"],
            capture_output=True, text=True, timeout=3,
        ).stdout.splitlines()
        for b in branches:
            b = b.strip()
            if b and b != "main":
                cnt = subprocess.run(
                    ["git", "-C", cwd, "rev-list", "--count", f"main..{b}"],
                    capture_output=True, text=True, timeout=3,
                ).stdout.strip()
                if cnt.isdigit() and int(cnt) > 0:
                    ahead_lines.append(f"  - {b}: {cnt} commits ahead of main")

        lines = [
            f"Branch: {branch}",
            f"Last Commit: {last_commit}",
            f"Uncommitted Changes: {dirty} files",
        ]
        if ahead_lines:
            lines.append("Branches ahead of main:")
            lines.extend(ahead_lines)
        return "\n".join(lines)
    except Exception:
        return "Git state unavailable."


def _find_agy_bin() -> str | None:
    for cand in (
        os.environ.get("AI_ROUTER_AGY_BIN"),
        shutil.which("agy"),
        str(Path.home() / ".gemini" / "bin" / "agy"),
        str(Path.home() / ".local" / "bin" / "agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _resolve_digest_model() -> str:
    env_model = os.environ.get("SU6I_DIGEST_MODEL", "").strip()
    if env_model:
        return env_model
    try:
        src_dir = str(common.REPO_ROOT / "src")
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        import delegate  # noqa: E402

        return delegate.resolve_model("gemini-hydrogen-low")
    except Exception:
        return "gemini-4-hydrogen-low"


def _summarize_with_agy(prompt: str) -> tuple[str, str]:
    agy_bin = _find_agy_bin()
    if not agy_bin:
        return "", "agy-not-found"
    model = _resolve_digest_model()
    try:
        res = subprocess.run(
            [agy_bin, "-p", prompt, "--model", model],
            capture_output=True,
            text=True,
            timeout=180,
            env={**os.environ, "SU6I_SUBAGENT": "1"},
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip(), model
    except Exception:
        pass
    return "", f"{model}-unavailable"


def _trigger_rag_ingest(session_md: Path) -> None:
    rag_script = common.REPO_ROOT / "src" / "rag_ingest.py"
    if not rag_script.is_file():
        return
    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    try:
        subprocess.run(
            [py, str(rag_script), "--receipt", str(session_md), "--collection", "sessions"],
            capture_output=True,
            timeout=45,
        )
    except Exception:
        pass


def write_digest(
    transcript_path: str,
    cwd: str,
    conversation_id: str,
    trigger: str,
    force: bool = False,
) -> bool:
    tp = Path(transcript_path)
    if not tp.is_file():
        return False

    slug = common.repo_slug(cwd)
    git_root = common.find_git_root(cwd)
    if not common.is_registered_project(slug, git_root):
        return False

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            offsets = json.loads(OFFSETS_PATH.read_text(encoding="utf-8"))
        except Exception:
            offsets = {}

        start = int(offsets.get(str(tp), 0))
        size = tp.stat().st_size
        if not force and (size - start) < MIN_DELTA_BYTES:
            return False

        text, user_turns, has_edits = common.extract_conversation_text(str(tp), start_offset=start)
        if not text:
            return False
        if not force and user_turns < MIN_USER_TURNS and not has_edits:
            return False

        git_facts = _git_facts(cwd)
        prompt = (
            "You are appending a short entry to a running engineering project journal "
            "(SESSION.md). Below is a condensed transcript of one Antigravity/Gemini "
            "coding session (human turns prefixed USER:, assistant turns prefixed ASSISTANT:). "
            "Write a concise summary in at most 300 tokens: what shipped or changed, "
            "what was decided, and what is left open. Be factual and terse — no filler, "
            "no markdown heading.\n\n"
            "GROUNDING RULE — a question is not an answer. Never record USER guesses or "
            "assumptions as established fact. Record a claim only when ASSISTANT settled it "
            "with tool output, file edits, or command results. Open questions go under "
            "what is left open. Do NOT claim anything about git branches, commits, merges, "
            "pushes, or passing tests; git facts are injected separately.\n\n"
            "Output ONLY the summary body.\n\n"
            "--- TRANSCRIPT ---\n" + text
        )

        summary, model_label = _summarize_with_agy(prompt)
        if not summary:
            model_label = f"RAW TAIL — {model_label}"
            summary = "```\n" + text[-6000:] + "\n```"

        ws = common.VAULT / slug / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        session_md = ws / "SESSION.md"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        marker = f"<!-- agy-session:{conversation_id} -->"

        block = (
            f"\n## Session digest — {ts} (auto · {trigger} · agy · {model_label} · $0)\n"
            f"{marker}\n"
            f"### Git Facts (Script Verified)\n{git_facts}\n\n"
            f"{summary}\n"
        )
        with session_md.open("a", encoding="utf-8") as fh:
            fh.write(block)

        offsets[str(tp)] = size
        try:
            OFFSETS_PATH.write_text(json.dumps(offsets, indent=1), encoding="utf-8")
        except OSError:
            pass

    _trigger_rag_ingest(session_md)
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="Write a grounded $0 Antigravity session digest")
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--conversation-id", default="unknown")
    ap.add_argument("--trigger", default="autosave")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    try:
        write_digest(
            transcript_path=args.transcript,
            cwd=args.cwd,
            conversation_id=args.conversation_id,
            trigger=args.trigger,
            force=args.force,
        )
    except Exception as exc:
        print(f"session_digest_worker error: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
