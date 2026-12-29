#!/usr/bin/env python3
"""hooks/agy/notice_flush.py — Antigravity PostInvocation notice flusher.

Antigravity PostToolUse hooks cannot emit systemMessage directly. PreToolUse
and PostToolUse hooks append lightweight notices via common.queue_notice(),
and this fast PostInvocation hook drains them into strict protojson
`injectSteps`.

User-only notices use `metadata.user_markdown` with empty `systemMessage` so
they display cleanly in the UI without spending model context tokens.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402


def main() -> None:
    payload = common.read_payload()
    notices = common.drain_notices(payload)
    if not notices:
        common.emit_empty()
        return

    steps = []
    user_lines = [n["text"] for n in notices if n.get("user_only")]
    model_lines = [n["text"] for n in notices if not n.get("user_only")]

    if user_lines:
        steps.append(
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": "\n".join(user_lines)},
                }
            }
        )
    if model_lines:
        steps.append({"systemMessage": {"systemMessage": "\n".join(model_lines)}})

    common.emit_inject_steps(steps)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        common.emit_empty()
    sys.exit(0)
