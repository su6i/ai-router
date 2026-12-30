#!/usr/bin/env python3
"""hooks/agy/stop_ops.py — Antigravity Stop lifecycle handler.

Antigravity does not have SessionEnd or PreCompact events, so Stop serves as
the end-of-turn persistence, snapshot, handoff backup, and quality-gate layer:

  1. Handoff transcript backup -> _memory/handoffs/ (keeps latest 40, debounced
     by transcript size delta so trivial turns don't churn backups).
  2. Deduplicated mechanical git snapshot -> ~/.gemini/antigravity-cli/session-data/
     and <vault>/<slug>/workspace/SESSION.md (only writes when repo state changed
     since the last snapshot for this conversation).
  3. Detached `id_alloc seed` sync.
  4. Detached $0 narrative digest backstop if a recent git commit (<3h) or large
     unsaved transcript delta (>120KB) happened without SESSION.md being updated.
  5. Heavy-session SESSION.md save gate: ONCE per session (when transcript >200KB,
     not continuationActive, and SESSION.md / architect-memory.md untouched since
     session start), returns {"decision": "continue", "reason": "..."} so the
     agent writes a curated summary before stopping.
  6. Advisory checks (rule-075 bare numbered decision lists & duplicate paragraph
     detection) queued as notices (never force-continues or burns extra turns).

Contract (Antigravity Stop):
  allow stop : {}
  force loop : {"decision": "continue", "reason": "..."}
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402

VENV_PYTHON = common.REPO_ROOT / ".venv" / "bin" / "python"
DIGEST_WORKER = Path(__file__).resolve().parent / "session_digest_worker.py"

HANDOFF_DIR = common.VAULT / "_memory" / "handoffs"
HANDOFF_KEEP = 40
HANDOFF_MIN_DELTA = 50_000

HEAVY_SESSION_BYTES = 200_000
RESAVE_DELTA_BYTES = 120_000

LIST_MARKER_RE = re.compile(r"^\s*(?:-\s+)?\d+[\.\)]\s+")
ID_PATTERN_RE = re.compile(r"[BTDN]-\d{3,4}")
HEADING_PATTERN_RE = re.compile(
    r"owner['’]?s?\s*(decision|action)|منتظر\s*(تصمیم|اقدام)",
    re.IGNORECASE,
)

MIN_DUP_BLOCK_CHARS = 120
DUP_CHAR_BUDGET = 300


def _spawn_detached(cmd: list[str], log_path: Path | None = None, env: dict[str, str] | None = None) -> None:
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
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        if log_fh is not None:
            log_fh.close()
    except Exception:
        pass


def maybe_backup_handoff(payload: dict[str, Any]) -> None:
    tp = common.get_transcript_path(payload)
    if not tp or not os.path.isfile(tp):
        return
    try:
        size = os.path.getsize(tp)
    except OSError:
        return
    cid = (common.get_conversation_id(payload) or "unknown")[:8]
    state = Path(tempfile.gettempdir()) / f"agy-handoff-size-{cid}"
    prev = 0
    if state.is_file():
        try:
            prev = int(state.read_text().strip() or "0")
        except ValueError:
            prev = 0
    if size - prev < HANDOFF_MIN_DELTA:
        return

    try:
        HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
        # Sweep any stray HANDOFF-* files at _memory root into handoffs/
        mem_root = common.VAULT / "_memory"
        for stray in mem_root.glob("HANDOFF-*"):
            if stray.is_file():
                dest = HANDOFF_DIR / stray.name
                if not dest.exists():
                    shutil.move(str(stray), str(dest))

        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = HANDOFF_DIR / f"{ts}_Stop_{cid}.jsonl"
        shutil.copy2(tp, out)
        old = sorted(HANDOFF_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[HANDOFF_KEEP:]
        for f in old:
            f.unlink(missing_ok=True)
        state.write_text(str(size), encoding="utf-8")
    except Exception:
        pass


def maybe_snapshot_repo(payload: dict[str, Any]) -> None:
    cwd = common.get_cwd(payload)
    cid = common.get_conversation_id(payload) or "unknown"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    day = datetime.now().strftime("%Y-%m-%d")

    git_root = common.find_git_root(cwd)
    if git_root:
        name = os.path.basename(git_root)
        try:
            branch = subprocess.run(
                ["git", "-C", cwd, "symbolic-ref", "--short", "-q", "HEAD"],
                capture_output=True, text=True, timeout=3,
            ).stdout.strip() or "detached"
            last = subprocess.run(
                ["git", "-C", cwd, "log", "--oneline", "-1"],
                capture_output=True, text=True, timeout=3,
            ).stdout.strip()
            dirty = len(
                subprocess.run(
                    ["git", "-C", cwd, "status", "--porcelain"],
                    capture_output=True, text=True, timeout=3,
                ).stdout.splitlines()
            )
            ahead = subprocess.run(
                ["git", "-C", cwd, "rev-list", "--count", "@{u}..HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            behind = subprocess.run(
                ["git", "-C", cwd, "rev-list", "--count", "HEAD..@{u}"],
                capture_output=True, text=True, timeout=3,
            )
            ahead_s = ahead.stdout.strip() if ahead.returncode == 0 else "-"
            behind_s = behind.stdout.strip() if behind.returncode == 0 else "-"
        except Exception as exc:
            common.log_guard_event("agy_stop_ops", "fail_open", "snapshot_git_failed", error=exc, extra={"runtime": "agy"})
            return
        fingerprint = f"{git_root}|{branch}|{last}|{dirty}|{ahead_s}|{behind_s}"
        block = (
            f"- **{ts}** · {name} · branch `{branch}` · dirty:{dirty} · ahead:{ahead_s} behind:{behind_s}\n"
            f"  - last: {last}\n"
            f"  - session: {cid}"
        )
    else:
        fingerprint = f"nogit|{cwd}"
        block = f"- **{ts}** · cwd `{cwd}` (not a git repo) · session: {cid}"

    # Deduplicate: only append a snapshot if repo state changed since last Stop in this session
    state_file = Path(tempfile.gettempdir()) / f"agy-snapshot-fp-{hashlib.sha1((cid + cwd).encode()).hexdigest()[:12]}"
    if state_file.is_file():
        try:
            if state_file.read_text(encoding="utf-8").strip() == fingerprint:
                return
        except OSError:
            pass
    try:
        state_file.write_text(fingerprint, encoding="utf-8")
    except OSError:
        pass

    # 1. Global dated snapshot log (under ~/.gemini/antigravity-cli/session-data)
    try:
        sdir = Path.home() / ".gemini" / "antigravity-cli" / "session-data"
        sdir.mkdir(parents=True, exist_ok=True)
        gf = sdir / f"{day}-auto-snapshots.md"
        if not gf.exists():
            gf.write_text(
                f"# Auto session snapshots — {day}\n\n"
                "_Mechanical, written by the Antigravity Stop hook._\n\n",
                encoding="utf-8",
            )
        with gf.open("a", encoding="utf-8") as fh:
            fh.write(block + "\n\n")
    except Exception:
        pass

    # 2. Vault SESSION.md (only for registered projects or repos under @-github)
    if git_root:
        slug = common.repo_slug(cwd)
        if common.is_registered_project(slug, git_root):
            try:
                ws = common.VAULT / slug / "workspace"
                ws.mkdir(parents=True, exist_ok=True)
                with (ws / "SESSION.md").open("a", encoding="utf-8") as fh:
                    fh.write(block + "\n\n")
            except Exception:
                pass


def maybe_seed_id_alloc() -> None:
    src_dir = common.REPO_ROOT / "src"
    if not (src_dir / "id_alloc.py").is_file():
        return
    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    env = {**os.environ, "PYTHONPATH": str(src_dir)}
    _spawn_detached([py, "-m", "id_alloc", "seed"], env=env)


def _trigger_digest_backstop(payload: dict[str, Any], trigger: str) -> None:
    tp = common.get_transcript_path(payload)
    if not tp or not os.path.isfile(tp):
        return
    py = str(VENV_PYTHON) if VENV_PYTHON.is_file() else sys.executable
    log_path = common.VAULT / "_memory" / "logs" / "agy-session-digest.log"
    _spawn_detached(
        [
            py,
            str(DIGEST_WORKER),
            "--transcript",
            tp,
            "--cwd",
            common.get_cwd(payload),
            "--conversation-id",
            common.get_conversation_id(payload) or "unknown",
            "--trigger",
            trigger,
        ],
        log_path=log_path,
    )


def maybe_commit_digest_backstop(payload: dict[str, Any]) -> None:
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
        common.log_guard_event("agy_stop_ops", "fail_open", "commit_digest_backstop_git_failed", error=exc, extra={"runtime": "agy"})
        return
    if (time.time() - last_commit) > 10800:
        return

    slug = common.repo_slug(cwd)
    sess = common.VAULT / slug / "workspace" / "SESSION.md"
    sess_mtime = int(sess.stat().st_mtime) if sess.is_file() else 0
    if sess_mtime < last_commit:
        _trigger_digest_backstop(payload, trigger="Stop-commit-backstop")


def check_heavy_session_gate(payload: dict[str, Any]) -> str | None:
    """Once-per-session gate forcing curated SESSION.md save on heavy sessions."""
    if os.environ.get("SESSION_SAVE_GATE", "on") == "off":
        return None
    if payload.get("continuationActive"):
        return None
    # Skip gate for delegated weaker subagents
    if common.is_weaker_subagent(payload):
        return None

    tp = common.get_transcript_path(payload)
    if not tp or not os.path.isfile(tp):
        return None

    try:
        st = os.stat(tp)
        tsize = st.st_size
        tbirth = getattr(st, "st_birthtime", st.st_ctime)
    except OSError:
        return None

    if tsize < HEAVY_SESSION_BYTES:
        return None

    cwd = common.get_cwd(payload)
    slug = common.repo_slug(cwd)
    if not common.is_registered_project(slug, common.find_git_root(cwd)):
        return None

    ws = common.VAULT / slug / "workspace"
    sess = ws / "SESSION.md"
    amem = ws / "architect-memory.md"
    smt = sess.stat().st_mtime if sess.is_file() else 0
    amt = amem.stat().st_mtime if amem.is_file() else 0

    mark_dir = Path(tempfile.gettempdir()) / "agy-session-save-gate"
    mark_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(tp.encode()).hexdigest()[:16]
    once_marker = mark_dir / f"{key}.blocked-once"
    size_marker = mark_dir / f"{key}.size"

    need: list[str] = []
    if smt < tbirth:
        need.append(str(sess))
    if amem.is_file() and amt < tbirth:
        need.append(str(amem))

    if need and not once_marker.exists():
        once_marker.touch()
        joined = " + ".join(need)
        common.log_guard_event("agy_session_save_gate", "block", "heavy_session_unsaved", extra={"runtime": "agy", "repo": slug})
        return (
            f"قانون صفر: سشن سنگین است ({tsize // 1000}KB) ولی این فایل(ها) از شروع سشن آپدیت نشده‌اند: {joined}. "
            "قبل از پیام پایانی خلاصه‌ی curated را در SESSION.md (و در صورت وجود architect-memory.md) ذخیره کن، بعد تمام کن."
        )

    # Soft path for stale SESSION.md after additional RESAVE_DELTA_BYTES of work
    seen = tsize
    if size_marker.is_file():
        try:
            kmt = size_marker.stat().st_mtime
            if smt <= kmt:
                seen = int(size_marker.read_text().strip() or str(tsize))
        except Exception:
            seen = tsize

    if (tsize - seen) > RESAVE_DELTA_BYTES:
        _trigger_digest_backstop(payload, trigger="Stop-delta-backstop")
        common.queue_notice(
            payload,
            f"⚠️ قانون صفر: از آخرین ذخیره‌ی SESSION.md حدود {(tsize - seen) // 1000}KB کار تازه انجام شده — دایجست خودکار ($0) در پس‌زمینه ثبت شد.",
            user_only=True,
        )

    try:
        size_marker.write_text(str(tsize), encoding="utf-8")
    except OSError:
        pass
    common.log_guard_event("agy_session_save_gate", "pass", "session_up_to_date_or_already_warned", extra={"runtime": "agy", "repo": slug})
    return None


def check_advisories(payload: dict[str, Any]) -> None:
    """Advisory-only checks (rule-075 identifiers + no-repetition). Never blocks Stop."""
    tp = common.get_transcript_path(payload)
    if not tp:
        return
    messages = common.extract_assistant_messages(tp)
    if not messages:
        return
    last_msg = messages[-1]

    # 1. Rule-075 identifier check
    lines = last_msg.splitlines()
    bare = [ln for ln in lines if LIST_MARKER_RE.match(ln) and not ID_PATTERN_RE.search(ln)]
    for i, ln in enumerate(lines):
        if HEADING_PATTERN_RE.search(ln):
            tail = "\n".join(lines[i:])
            if not ID_PATTERN_RE.search(tail):
                bare.append(ln)
            break
    if bare:
        common.queue_notice(
            payload,
            "⚠️ Rule 075: لیست تصمیم/اقدام با شماره‌گذاری خام (1/2/3) دیده شد — در پیام بعدی از شناسه‌ی پایدار (B-/T-/D-/N-) استفاده کن.",
            user_only=True,
        )

    # 2. No-repetition check
    if len(messages) >= 2:
        def _paras(text: str):
            clean = re.sub(r"```.*?```", "", text, flags=re.S)
            for blk in re.split(r"\n\s*\n", clean):
                n = " ".join(blk.split())
                if len(n) >= MIN_DUP_BLOCK_CHARS:
                    yield n

        earlier = set()
        for m in messages[:-1]:
            earlier.update(_paras(m))
        repeats = [p for p in _paras(last_msg) if p in earlier]
        dup_chars = sum(len(p) for p in repeats)
        if dup_chars > DUP_CHAR_BUDGET:
            common.queue_notice(
                payload,
                f"⚠️ تکرار (D-125): {len(repeats)} پاراگراف ({dup_chars} کاراکتر) عیناً تکرار شد — دفعه بعد به شناسه ارجاع بده.",
                user_only=True,
            )


def evaluate(payload: dict[str, Any]) -> str | None:
    reason = str(payload.get("terminationReason") or "")
    if reason and reason not in ("NO_TOOL_CALL",):
        return None

    maybe_backup_handoff(payload)
    maybe_snapshot_repo(payload)
    maybe_seed_id_alloc()
    maybe_commit_digest_backstop(payload)
    check_advisories(payload)
    return check_heavy_session_gate(payload)


def main() -> None:
    payload = common.read_payload()
    continue_reason = evaluate(payload)
    if continue_reason:
        common.emit_stop_continue(continue_reason)
    else:
        common.emit_empty()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        common.log_guard_event("agy_stop_ops", "fail_open", "unhandled_exception", error=exc, extra={"runtime": "agy"})
        common.emit_empty()
    sys.exit(0)
