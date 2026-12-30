#!/usr/bin/env python3
"""hooks/agy/post_tool_ops.py — Antigravity PostToolUse consolidated handler.

Runs synchronously after tool completion (must stay fast — heavy work detaches):
  1. Instant RAG ingest (write_file / edit_file / run_command touching vault .md/.txt)
     with 60s per-file debounce + single-flight lock (parity with rag-session-ingest.sh)
  2. Context size warnings at 100k and 150k tokens (parity with context-warn.py)
  3. Auto-save session digest trigger on git commit/merge OR every 50k tokens
     (parity with session-autosave.sh)
  4. Post-commit SESSION.md freshness check (parity with check-session-saved.sh)

Because Antigravity PostToolUse output only accepts `{}` or `{"overwriteResult": ...}`,
advisory notices are queued via common.queue_notice() and flushed by notice_flush.py
on PostInvocation.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

VENV_PYTHON = common.REPO_ROOT / ".venv" / "bin" / "python"
RAG_SCRIPT = common.REPO_ROOT / "src" / "rag_ingest.py"
DIGEST_WORKER = Path(__file__).resolve().parent / "session_digest_worker.py"

RAG_STAMPS_DIR = Path(tempfile.gettempdir()) / "agy-rag-ingest"
RAG_LOCK_DIR = RAG_STAMPS_DIR / ".running.lock"
RAG_DEBOUNCE_S = 60
RAG_RECENT_WINDOW_S = 120

WARN_THRESHOLDS = (100_000, 150_000)
WARN_MSG = (
    "⚠️ کانتکست ~{k}k توکن شد — قدم فعلی را تمام کن، SESSION.md را "
    "به‌روز کن، بعد /compact یا برای تسک بعدی /clear."
)

GIT_COMMIT_MERGE_RE = re.compile(r"\bgit\s+(commit|merge)\b")
GIT_COMMIT_PUSH_RE = re.compile(r"\bgit\b.*\b(commit|push)\b")


def _in_sessions_corpus(path: str) -> bool:
    vault_str = str(common.VAULT)
    norm = os.path.abspath(path)
    if not norm.startswith(vault_str + os.sep):
        return False
    if not (norm.endswith(".md") or norm.endswith(".txt")):
        return False
    if os.path.basename(norm).startswith("."):
        return False
    rel = norm[len(vault_str) + 1 :]
    return rel.startswith("_memory" + os.sep) or (os.sep + "workspace" + os.sep) in (os.sep + rel)


def _fresh_stamp(path: str) -> bool:
    key = hashlib.sha1(path.encode()).hexdigest()
    stamp = RAG_STAMPS_DIR / f"{key}.stamp"
    if not stamp.is_file():
        return False
    return (time.time() - stamp.stat().st_mtime) < RAG_DEBOUNCE_S


def _spawn_detached(cmd: list[str], log_path: Path | None = None) -> None:
    try:
        log_fh = None
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "ab")
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh or subprocess.DEVNULL,
            stderr=log_fh or subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        if log_fh is not None:
            log_fh.close()
    except Exception:
        pass


def maybe_rag_ingest(tool_name: str, args: dict[str, Any]) -> None:
    if os.environ.get("RAG_INGEST_HOOK", "on") == "off":
        return
    if tool_name not in ("write_file", "edit_file", "run_command"):
        return
    if not RAG_SCRIPT.is_file():
        return

    RAG_STAMPS_DIR.mkdir(parents=True, exist_ok=True)
    targets: list[str] = []

    if tool_name in ("write_file", "edit_file"):
        target = str(args.get("Path") or "")
        if target and os.path.isfile(target) and _in_sessions_corpus(target) and not _fresh_stamp(target):
            targets.append(os.path.abspath(target))
    elif tool_name == "run_command":
        if not args.get("CommandLine"):
            return
        cutoff = time.time() - RAG_RECENT_WINDOW_S
        vault = common.VAULT
        if vault.is_dir():
            for root, _dirs, files in os.walk(vault):
                for fname in files:
                    if fname.startswith(".") or not (fname.endswith(".md") or fname.endswith(".txt")):
                        continue
                    full = os.path.join(root, fname)
                    if not _in_sessions_corpus(full):
                        continue
                    try:
                        if os.path.getmtime(full) >= cutoff and not _fresh_stamp(full):
                            targets.append(full)
                            if len(targets) >= 5:
                                break
                    except OSError:
                        continue
                if len(targets) >= 5:
                    break

    if not targets:
        return

    # Single-flight lock (avoid concurrent ~1.5GB E5 model loads)
    try:
        os.mkdir(RAG_LOCK_DIR)
    except FileExistsError:
        try:
            if (time.time() - os.path.getmtime(RAG_LOCK_DIR)) > 600:
                os.rmdir(RAG_LOCK_DIR)
        except OSError:
            pass
        return
    except OSError:
        return

    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    log_path = common.VAULT / "_memory" / "logs" / "rag-session-ingest.log"

    # Stamp immediately so rapid follow-up edits don't double-queue
    for t in targets:
        key = hashlib.sha1(t.encode()).hexdigest()
        try:
            (RAG_STAMPS_DIR / f"{key}.stamp").touch()
        except OSError:
            pass

    runner = (
        "import os, subprocess, sys\n"
        "py, script, lock = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "try:\n"
        "    for path in sys.argv[4:]:\n"
        "        subprocess.run([py, script, '--receipt', path, '--collection', 'sessions'], check=False)\n"
        "finally:\n"
        "    try: os.rmdir(lock)\n"
        "    except OSError: pass\n"
    )
    _spawn_detached([py, "-c", runner, py, str(RAG_SCRIPT), str(RAG_LOCK_DIR), *targets], log_path=log_path)


def maybe_context_warn(payload: dict[str, Any]) -> None:
    tp = common.get_transcript_path(payload)
    if not tp:
        return
    tokens = common.get_context_tokens(tp)
    if tokens < WARN_THRESHOLDS[0]:
        return
    cid = common.get_conversation_id(payload) or "nosession"
    state_dir = Path(tempfile.gettempdir()) / f"agy-context-warn-{cid}"
    state_dir.mkdir(parents=True, exist_ok=True)
    for th in WARN_THRESHOLDS:
        marker = state_dir / str(th)
        if tokens >= th and not marker.exists():
            marker.touch()
            common.log_guard_event("agy_context_warn", "warn", f"context_threshold_{th // 1000}k", extra={"runtime": "agy", "tokens": tokens})
            common.queue_notice(payload, WARN_MSG.format(k=th // 1000), user_only=False)
            return


def maybe_autosave_digest(payload: dict[str, Any], tool_name: str, args: dict[str, Any]) -> None:
    if os.environ.get("SESSION_AUTOSAVE", "on") == "off":
        return
    tp = common.get_transcript_path(payload)
    if not tp or not os.path.isfile(tp):
        return

    cmd = str(args.get("CommandLine") or "") if tool_name == "run_command" else ""
    is_git_commit = bool(cmd and GIT_COMMIT_MERGE_RE.search(cmd))

    try:
        step = int(os.environ.get("SESSION_AUTOSAVE_TOKENS", "50000"))
    except ValueError:
        step = 50000

    tokens = common.get_context_tokens(tp)
    mark_dir = Path(tempfile.gettempdir()) / "agy-session-autosave"
    mark_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(tp.encode()).hexdigest()
    tok_file = mark_dir / f"{key}.tokens"
    last_tok = 0
    if tok_file.is_file():
        try:
            last_tok = int(tok_file.read_text().strip() or "0")
        except ValueError:
            last_tok = 0

    if not is_git_commit and tokens < (last_tok + step):
        return

    try:
        tok_file.write_text(str(tokens), encoding="utf-8")
    except OSError:
        pass

    cwd = common.get_cwd(payload)
    cid = common.get_conversation_id(payload) or "unknown"
    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    log_path = common.VAULT / "_memory" / "logs" / "agy-session-digest.log"
    trigger = "git-commit" if is_git_commit else f"{tokens // 1000}k-tokens"

    _spawn_detached(
        [
            py,
            str(DIGEST_WORKER),
            "--transcript",
            tp,
            "--cwd",
            cwd,
            "--conversation-id",
            cid,
            "--trigger",
            trigger,
            *(["--force"] if is_git_commit else []),
        ],
        log_path=log_path,
    )

    if is_git_commit:
        common.queue_notice(payload, "💾 تغییر گیت — ذخیره‌ی خودکار دایجست سشن در پس‌زمینه ($0).", user_only=True)
    else:
        common.queue_notice(
            payload,
            f"💾 سشن از مرز {step // 1000}k توکن گذشت — ذخیره‌ی خودکار دایجست در پس‌زمینه ($0).",
            user_only=True,
        )


def maybe_post_commit_session_check(payload: dict[str, Any], tool_name: str, args: dict[str, Any]) -> None:
    if tool_name != "run_command":
        return
    cmd = str(args.get("CommandLine") or "")
    if not GIT_COMMIT_PUSH_RE.search(cmd):
        return

    cwd = common.get_cwd(payload)
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "log", "-1", "--format=%ct"],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode != 0 or not proc.stdout.strip().isdigit():
            return
        last_commit = int(proc.stdout.strip())
    except Exception as exc:
        common.log_guard_event("agy_post_commit_check", "fail_open", "git_log_failed", error=exc, extra={"runtime": "agy"})
        return

    if (time.time() - last_commit) > 10800:
        return

    slug = common.repo_slug(cwd)
    sess = common.VAULT / slug / "workspace" / "SESSION.md"
    sess_mtime = int(sess.stat().st_mtime) if sess.is_file() else 0
    if sess_mtime < last_commit:
        common.log_guard_event("agy_post_commit_check", "warn", "session_md_stale_after_commit", extra={"runtime": "agy", "repo": slug})
        common.queue_notice(
            payload,
            f"⚠️ کد کامیت شد ولی SESSION.md ({slug}) هنوز آپدیت نشده — قبل از /clear خلاصه‌ی سشن را ثبت کن.",
            user_only=False,
        )
    else:
        common.queue_notice(payload, f"✅ SESSION.md ({slug}) به‌روز است — /clear امن است.", user_only=True)


def run(payload: dict[str, Any]) -> None:
    tool_name, args = common.get_tool_call(payload)
    maybe_rag_ingest(tool_name, args)
    maybe_context_warn(payload)
    maybe_autosave_digest(payload, tool_name, args)
    maybe_post_commit_session_check(payload, tool_name, args)


def main() -> None:
    payload = common.read_payload()
    run(payload)
    common.emit_empty()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        common.log_guard_event("agy_post_tool_ops", "fail_open", "unhandled_exception", error=exc, extra={"runtime": "agy"})
        common.emit_empty()
    sys.exit(0)
