#!/usr/bin/env python3
"""hooks/layer_guard.py — PreToolUse hook enforcing rule 085 §Three-Layer Delegation.

Denies `mcp__ai-router__delegate_worker` / `delegate_agent` when the caller is a
top-level premium session (manager or architect). Rule 085 fixes the shape:

    layer 3 architect  ->  layer 2 Sonnet dispatcher/reviewer  ->  layer 1 agy ($0)

The architect may drop *itself* (the manager can write the WO), but it may never
drop layer 2 and talk to the worker directly: doing so pulls the worker's output
into the premium context, which is the exact quota burn the three layers exist to
prevent, and it removes the neutral reviewer that catches worker overclaim.

Escape hatch — layer 2 only. A Sonnet subagent dispatching a WO sets
`SU6I_LAYER2=1` in its environment (or the payload carries a subagent marker) and
passes through. There is no second-attempt bypass here, unlike delegate_nudge.py:
the layer boundary is a topology invariant, not a judgement call.

Registered in ~/.claude/settings.json:
    PreToolUse  matcher "mcp__ai-router__delegate_worker|mcp__ai-router__delegate_agent"
                ->  python3 <this file>

Contract (Claude Code hooks):
    stdin  : JSON {session_id, tool_name, tool_input, ...}
    stdout : {"hookSpecificOutput": {"hookEventName": "PreToolUse",
              "permissionDecision": "deny", "permissionDecisionReason": ...}}
    exit 0 always; empty stdout = allow. Fail-open on any error — a broken hook
    must never block real work.

Every decision is appended to $VAULT/_memory/logs/layer-guard.jsonl, including the
raw payload keys and the delegation policy snapshot it acted on. That log is how
we confirm empirically which field Claude Code uses to mark a subagent call, so
the marker list below can stop being a guess.
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_HOOKS_DIR = str(Path(__file__).resolve().parent)
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)
try:
    from guard_log import log_guard_event
except Exception:
    def log_guard_event(*_args, **_kwargs) -> None:
        pass

LOG_PATH = Path.home() / ".local/share/agent-projects/_memory/logs/layer-guard.jsonl"

GUARDED_TOOLS = {
    "mcp__ai-router__delegate_worker",
    "mcp__ai-router__delegate_agent",
}

# Payload fields that, when present and truthy, mean "this call comes from a
# subagent, not the top-level session". Confirmed entries stay; unconfirmed ones
# are carried here so the log can prove or drop them.
SUBAGENT_MARKER_KEYS = ("subagent_type", "agent_type", "parent_session_id", "agent_id")

DEFAULT_POLICY = {
    "enforce_layer2": True,
    "layer2_model": "sonnet",
    "allow_architect_as_reviewer_when_l1_exhausted": True,
    "worker_ladder": [],
    "never_auto": ["deepseek-*", "minimax*"],
    "probe_timeout_s": 25,
    "probe_cache_ttl_s": 300,
}

REASON_TEMPLATE = (
    "rule 085 §Three-Layer Delegation: a top-level premium session may not call "
    "{tool} directly. The chain is architect -> {layer2_model} dispatcher/reviewer -> "
    "L1 worker. You may drop the architect layer, never layer 2.\n\n"
    "Do this instead: write/point to the WO file, then spawn the dispatcher —\n"
    "  Agent(subagent_type=\"general-purpose\", model=\"{layer2_model}\",\n"
    "        prompt=\"Dispatch WO <path> via mcp__ai-router__delegate_worker, "
    "review the result architect-style (tests from a neutral CWD, DoD checked live, "
    "executor claims distrusted), repair+amend on the branch, hand up only with "
    "green tests. Return branch+SHA+test output only — no diffs.\")\n\n"
    "Why the hook and not a reminder: this rule was written 2026-07-28 and broken "
    "in every session since, because ~/.claude/CLAUDE.md told the opposite. Prose "
    "lost; the deny stays.\n\n"
    "Layer 2 itself is exempt: the dispatcher runs with SU6I_LAYER2=1 set."
)


def _vault_root() -> Path:
    env_dir = os.environ.get("AI_ROUTER_DATA_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local/share/agent-projects/ai-router"


def _load_policy() -> dict:
    policy_path = _vault_root() / "data" / "delegation_policy.json"
    if not policy_path.exists():
        return dict(DEFAULT_POLICY)
    try:
        data = json.loads(policy_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return dict(DEFAULT_POLICY)
        merged = dict(DEFAULT_POLICY)
        merged.update(data)
        if not isinstance(merged["enforce_layer2"], bool):
            merged["enforce_layer2"] = True
        if not isinstance(merged["layer2_model"], str) or not merged["layer2_model"].strip():
            merged["layer2_model"] = DEFAULT_POLICY["layer2_model"]
        if not isinstance(merged["allow_architect_as_reviewer_when_l1_exhausted"], bool):
            merged["allow_architect_as_reviewer_when_l1_exhausted"] = True
        if not isinstance(merged["worker_ladder"], list):
            merged["worker_ladder"] = []
        if not isinstance(merged["probe_cache_ttl_s"], (int, float)) or merged["probe_cache_ttl_s"] < 0:
            merged["probe_cache_ttl_s"] = DEFAULT_POLICY["probe_cache_ttl_s"]
        return merged
    except Exception as exc:
        log_guard_event("layer_guard", "fail_open", "policy_load_failed", error=exc)
        return dict(DEFAULT_POLICY)


def _policy_snapshot(policy: dict) -> dict:
    return {
        "enforce_layer2": policy.get("enforce_layer2"),
        "layer2_model": policy.get("layer2_model"),
        "allow_architect_as_reviewer_when_l1_exhausted": policy.get(
            "allow_architect_as_reviewer_when_l1_exhausted"
        ),
        "probe_cache_ttl_s": policy.get("probe_cache_ttl_s"),
    }


def _check_l1_exhausted(policy: dict) -> tuple[bool, dict | None]:
    free_rungs = [
        r for r in policy.get("worker_ladder", [])
        if isinstance(r, dict) and r.get("cost") == "free"
    ]
    if not free_rungs:
        return False, None

    cache_path = _vault_root() / "data" / "quota_probe.json"
    if not cache_path.exists():
        return False, None

    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        probed_at_str = cache.get("probed_at")
        if not probed_at_str:
            return False, None
        probed_at = datetime.fromisoformat(probed_at_str)
        if probed_at.tzinfo is None:
            probed_at = probed_at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - probed_at).total_seconds()
        ttl = policy.get("probe_cache_ttl_s", 300)
        if age > ttl:
            return False, None

        probe_map = {}
        for item in cache.get("ladder", []):
            if isinstance(item, dict):
                probe_map[(item.get("channel"), item.get("model"))] = item

        down_rungs = []
        for rung in free_rungs:
            key = (rung.get("channel"), rung.get("model"))
            item = probe_map.get(key)
            if not item or item.get("status") not in ("exhausted", "unreachable"):
                return False, None
            down_rungs.append({
                "channel": item.get("channel"),
                "model": item.get("model"),
                "status": item.get("status"),
                "resets_in": item.get("resets_in"),
            })
        return True, {"probed_at": probed_at_str, "down_rungs": down_rungs}
    except Exception as exc:
        log_guard_event("layer_guard", "fail_open", "quota_probe_read_failed", error=exc)
        return False, None


def _log(record: dict) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _is_layer2(payload: dict) -> bool:
    if os.environ.get("SU6I_LAYER2") == "1":
        return True
    return any(payload.get(key) for key in SUBAGENT_MARKER_KEYS)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        log_guard_event("layer_guard", "fail_open", "invalid_stdin_json", error=exc)
        return  # fail-open

    tool = payload.get("tool_name") or ""
    if tool not in GUARDED_TOOLS:
        return

    policy = _load_policy()
    snapshot = _policy_snapshot(policy)
    base_log = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": tool,
        "session_id": payload.get("session_id"),
        "cwd": payload.get("cwd"),
        "env_layer2": os.environ.get("SU6I_LAYER2") == "1",
        "payload_keys": sorted(payload.keys()),
        "policy": snapshot,
    }

    if _is_layer2(payload):
        _log({**base_log, "decision": "allow"})
        log_guard_event("layer_guard", "pass", "layer2_exempt", extra={"tool": tool})
        return

    if not policy.get("enforce_layer2", True):
        _log({**base_log, "decision": "allow", "reason": "enforce_layer2=false"})
        log_guard_event("layer_guard", "pass", "enforce_layer2=false", extra={"tool": tool})
        return

    if policy.get("allow_architect_as_reviewer_when_l1_exhausted", True):
        all_down, evidence = _check_l1_exhausted(policy)
        if all_down and evidence:
            rungs_desc = ", ".join(
                f"{r['channel']}/{r['model']}={r['status']}"
                + (f" (resets {r['resets_in']})" if r.get("resets_in") else "")
                for r in evidence["down_rungs"]
            )
            warning = (
                f"D-252 PERMIT WITH WARNING: allowing top-level {tool} because "
                f"all free L1 rungs are unavailable ({rungs_desc}; probed at "
                f"{evidence['probed_at']})."
            )
            _log({**base_log, "decision": "allow_l1_exhausted", "evidence": evidence})
            log_guard_event("layer_guard", "warn", "l1_exhausted_permit_with_warning", extra={"tool": tool})
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "allow",
                            "permissionDecisionReason": warning,
                        }
                    }
                )
            )
            return

    _log({**base_log, "decision": "deny"})
    log_guard_event("layer_guard", "block", "direct_top_level_call", extra={"tool": tool})
    reason = REASON_TEMPLATE.format(tool=tool, layer2_model=policy["layer2_model"])
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log_guard_event("layer_guard", "fail_open", "unhandled_exception", error=exc)
    sys.exit(0)
