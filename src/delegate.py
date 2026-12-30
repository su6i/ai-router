#!/usr/bin/env python3
"""delegate.py — single LLM gateway for grunt-work, with PROOF + audit + memory.

Every call prints the model name ECHOED BY THE PROVIDER'S SERVER (not by us), the
response id, token usage and computed cost — then appends one line to audit.log so
you have an independent ledger. Optional conversation memory (--session) makes coding
iterative ("now add tests") instead of one-shot.

Providers:
  agy     — newest Gemini Pro via the `agy` CLI, Google AI Pro subscription ($0);
            the generation is resolved from the live CLI catalog, never hardcoded
  minimax — MiniMax-M3 (prepaid, spend first)
  flash   — deepseek-flash    pro — deepseek-v4-pro    grok — grok-4.3

Note: `gemini`/`gemini-lite`/`gemma` (the free-quota Gemini API channel) were
REMOVED 2026-07-27 — they silently overrode the $0 `agy` default and 429'd
into paid fallback constantly. See REMOVED_MODELS below; resolve_model()
raises loudly for these names instead of silently remapping them.

Usage:
  python3 delegate.py -p "prompt"                       # default model = minimax
  python3 delegate.py --model deepseek-flash --plan PLAN.md --out ANSWER.md
  python3 delegate.py --audit                           # print the ledger

  # worker mode (SPEC v1) — cheap model reads/rewrites files on disk directly;
  # the generated code NEVER enters this process's stdout/context, only a
  # short summary does.
  python3 delegate.py --model flash --files "src/foo.py,tests/test_foo.py" \
      --allow-write "src/**,tests/**" --verify "uv run pytest -q" \
      -p "add a docstring to foo()"

Keys come from the vault .env (_shared, then this project's own override — rule 035
layered secrets). No key is printed in full.
Claude is intentionally NOT reachable here — grunt work never falls back to the
subscription. See STRATEGY.md (source of truth) for the routing policy.
"""  # noqa: EXE001
import argparse
from contextlib import contextmanager
import copy
import datetime as dt
from datetime import datetime, timezone
import fnmatch
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path

import httpx

HTTP_TIMEOUT = 180
VERIFY_TIMEOUT = 600
GIT_TIMEOUT = 3
CODE_EXTENSIONS = {".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".go", ".rs"}
DEFAULT_MAX_FILES_PER_RUN = 8
# T-959. The file cap alone does not bound a delegation: two files are enough
# to send megabytes when one of them is src/delegate.py. Ledger evidence
# 2026-09-06 — ten runs burned 93% of two days of agy quota, and the cause was
# input size, not retries: `in` per run went from a historical 100-400k tokens
# to 1.9M and 2.75M, which agy then replayed as cache (one run: 49.8M cache
# tokens). Two of those runs wrote no files at all and still burned 27M and
# 19M. 400 KB is roughly 100k tokens, at the top of the range that used to
# leave half the weekly quota unspent.
DEFAULT_MAX_INPUT_BYTES_PER_RUN = 400_000
SQLITE_TIMEOUT = 5
CACHE_MAX_ROWS = 5000
CACHE_MAX_AGE_DAYS = 90
# xAI /v1/responses: default cap on server-side web_search calls per request.
# A live A/B (2026-07-27) found an uncapped grok-4.5 question made 15 calls,
# pulled 209,956 input tokens, and cost $0.389 in a single call (at
# $0.005/call plus the search-result tokens, an unbounded question can cost
# 100x what the caller expects). Overridable via --max-tool-calls / MCP arg.
XAI_MAX_TOOL_CALLS = 6
# From 2026-09-21, xAI x_search bills per item (/1k posts, /1k profiles)
# instead of per call. Owner order: never enable X Search in our search path.
# web_search is the only allowed search tool.
_XAI_ALLOWED_SEARCH_TOOLS = ("web_search",)

logger = logging.getLogger("ai_router")

_KEY_PARAM_RE = re.compile(r"([?&]key=)[^&\s'\"]+")

def _redact(text: str) -> str:
    """Scrub secrets from any text, masking the key (showing last 4 chars)."""
    if not isinstance(text, str):
        return text
    
    def mask_param(match):
        prefix = match.group(1)
        val = match.group(0)[len(prefix):]
        if len(val) > 4:
            return f"{prefix}<redacted...{val[-4:]}>"
        return f"{prefix}<redacted>"
        
    text = _KEY_PARAM_RE.sub(mask_param, text)
    
    for spec in MODELS.values():
        env_name = spec.get("key")
        if env_name:
            value = os.environ.get(env_name)
            if value:
                if len(value) > 4:
                    text = text.replace(value, f"<{env_name}...{value[-4:]}>")
                else:
                    text = text.replace(value, f"<{env_name}>")
    return text

class RedactingFilter(logging.Filter):
    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact(str(arg)) if isinstance(arg, str) else arg for arg in record.args)
        return True

class ProviderError(Exception):
    def __init__(self, model, status, short_reason, quota_annotated: bool = False):
        short_reason = _redact(short_reason)
        super().__init__(f"{model} failed: HTTP {status} ({short_reason})")
        self.model = model
        self.status = status
        self.short_reason = short_reason
        self.quota_annotated = quota_annotated


# The install dirs `_cli_bin` falls back to when PATH is thin, in search order.
# Defined once: the resolver walks it and the NOT_FOUND message reports it, and a
# second copy would let the two drift apart silently.
_CLI_FALLBACK_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.bun/bin", "/usr/bin")


def _cli_bin(name: str) -> str | None:
    """Resolve the absolute path to an external CLI binary (e.g. "agy", "codex").

    The MCP server that runs this module is spawned by the Claude Code host,
    not by a login shell, so it does NOT inherit a login PATH. A bare binary
    name (e.g. `["agy", "-p", ...]` in subprocess.run/Popen) silently resolves
    to NOT_FOUND in that environment even though the same name works fine in
    an interactive shell. This resolver is the single source of truth for
    finding these binaries; every call site must use it instead of relying on
    the inherited PATH.

    Resolution order, first hit wins:
      1. env override `AI_ROUTER_<NAME>_BIN` (name upper-cased, e.g.
         `AI_ROUTER_AGY_BIN` for name="agy") — used as-is only if it points at
         an existing, executable file; otherwise treated as unset (falls
         through to the next step rather than erroring).
      2. `shutil.which(name)` — normal PATH lookup, works when PATH is not
         thin (e.g. interactive/dev shells).
      3. a fixed list of common install directories, each checked with
         `os.access(p, os.X_OK)`: `~/.local/bin`, `/opt/homebrew/bin`,
         `/usr/local/bin`, `~/.bun/bin`, `/usr/bin`.

    Returns the absolute path as a string, or None when nothing matched in
    any of the three steps.
    """
    env_var = f"AI_ROUTER_{name.upper()}_BIN"
    override = os.environ.get(env_var)
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override

    which_hit = shutil.which(name)
    if which_hit:
        return which_hit

    for d in _CLI_FALLBACK_DIRS:
        candidate = os.path.join(os.path.expanduser(d), name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    return None


def _cli_bin_search_dirs() -> list[str]:
    """The fallback install dirs `_cli_bin` checks, expanded, in search order.

    Exists so error messages and tests can report/assert the exact search
    list without duplicating it.
    """
    return [os.path.expanduser(d) for d in _CLI_FALLBACK_DIRS]


def _require_cli_bin(name: str) -> str:
    """`_cli_bin`, but raises the channel's NOT_FOUND instead of returning None.

    Every call site that cannot proceed without the binary uses this, so the
    error text — which env var fixes it, which directories were searched — is
    written once rather than restated per channel.
    """
    path = _cli_bin(name)
    if path is None:
        env_var = f"AI_ROUTER_{name.upper()}_BIN"
        raise ProviderError(name, "NOT_FOUND",
            f"{name} binary not found (checked ${env_var}, PATH, and {_cli_bin_search_dirs()}). "
            f"Set {env_var} to the {name} binary's absolute path.")
    return path

# xAI's /v1/responses endpoint reports its OWN billed cost in
# usage.cost_in_usd_ticks (1 tick = 1e-10 USD) — this is ground truth
# (WO-ai-router-0024, live-verified 2026-07-27) and MUST override the
# token-table estimate, because each server-side web_search call bills a
# flat $0.005 that no token count can see. call_xai_responses stashes it
# here (module-level, not a return value) so the existing 7-tuple
# provider-call contract every caller relies on stays unchanged; the caller
# pops it right after invoking the provider function.
_LAST_TRUE_COST: dict | None = None


def _pop_last_true_cost() -> dict | None:
    global _LAST_TRUE_COST
    val = _LAST_TRUE_COST
    _LAST_TRUE_COST = None
    return val


def compute_token_cost(spec: dict, pin: int, pout: int, cached: int,
                       now_utc: datetime | None = None) -> float:
    """Table-based fallback cost — used whenever a provider does not report
    a true billed cost (every provider except xAI's /v1/responses). Honors
    cin_cached for the cached slice of pin, and the long-context surcharge
    some providers apply once pin exceeds long_ctx_threshold input tokens
    (cin_long/cout_long) — unmodelled before WO-ai-router-0024, which
    under-reported cost on any call whose prompt exceeded that threshold.
    """
    cached = min(cached, pin)
    threshold = spec.get("long_ctx_threshold")
    if threshold is not None and pin > threshold:
        cin, cout = spec.get("cin_long", spec["cin"]), spec.get("cout_long", spec["cout"])
    else:
        cin, cout = spec["cin"], spec["cout"]
    cin_cached = spec.get("cin_cached", cin)
    cost = (pin - cached) / 1e6 * cin + cached / 1e6 * cin_cached + pout / 1e6 * cout
    if "deepseek.com" in spec.get("url", ""):
        effective_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
        if deepseek_is_peak(effective_now):
            cost *= DEEPSEEK_OFF_PEAK_MULTIPLIER
    return cost


def _post_with_retry(model, *args, **kwargs):
    kwargs["timeout"] = HTTP_TIMEOUT
    max_attempts = 3
    sleeps = [1, 3]
    for attempt in range(max_attempts):
        try:
            r = httpx.post(*args, **kwargs)
            if r.status_code == 200:
                return r
            if r.status_code in (429, 500, 502, 503, 504):
                status = r.status_code
                reason = r.reason_phrase
            else:
                raise ProviderError(model, r.status_code, r.reason_phrase)
        except httpx.TimeoutException:
            status = "TIMEOUT"
            reason = "timeout"
        except httpx.RequestError as e:
            status = "NETWORK_ERROR"
            reason = f"{type(e).__name__}: {e!s}"

        if attempt < max_attempts - 1:
            time.sleep(sleeps[attempt])
        else:
            raise ProviderError(model, status, reason)


def _agent_projects_root() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "agent-projects"


def _vault_root() -> Path:
    """rule-035 resolver for THIS tool's own state (not the caller's cwd/project).

    delegate.py's cache/audit/sessions always live in the ai-router project vault,
    regardless of which repo invoked it (e.g. via the `r()` shell wrapper).
    """
    if override := os.environ.get("AI_ROUTER_DATA_DIR"):
        return Path(override).expanduser()
    return _agent_projects_root() / "ai-router"


AGENT_PROJECTS = _agent_projects_root()
# Sized so the real WORKER-RULES.md (~11 KB on 2026-09-01) fits whole. At the
# original 4000 it silently dropped 64% of the file — including most of the
# recorded defect patterns and the per-model notes — so workers were being
# handed the header of the rules and none of the rules that matter. This is a
# safety valve against an unbounded file, not a budget to tune down.
WORKER_RULES_MAX_CHARS = 16000
_WORKER_RULES_CACHE: dict = {}
_worker_rules_truncated_warned = False

VAULT = _vault_root()
DATA_DIR = VAULT / "data"
DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
SECRETS_DIR = VAULT / "secrets"
AUDIT = DATA_DIR / "audit.log"
BUDGETS = DATA_DIR / "budgets.json"
SESSIONS = DATA_DIR / "sessions"
CACHE = DATA_DIR / "cache.db"

# key -> provider spec. provider: "openai" (OpenAI-compatible) or "gemini".
# Priority (per STRATEGY.md): MiniMax first (prepaid, never recharged) → DeepSeek → Grok.
# Gemini is FREE ($0) but rate-limited (~a few req) — good for light chat/code one-shots.
# cin_cached provenance: minimax 0.06 = owner's real billing (2026-07-13);
# deepseek: email effective 2026-09-10 04:00 UTC, off-peak prices per 1M tokens
# (cache-hit-in $0.003, cache-miss-in $0.15, output $0.60), V4.1 Flash serving
# all Pro requests at Flash price until V4.1 Pro ships.
MODELS = {
    "minimax": {"api": "MiniMax-M3",        "provider": "openai", "url": "https://api.minimax.io/v1",
                    "cin": 0.30, "cin_cached": 0.06, "cout": 1.20, "key": "MINIMAX_API_KEY", "quota_channel": "minimax-api"},
    "flash":   {"api": "deepseek-flash",    "provider": "openai", "url": "https://api.deepseek.com/v1",
                    "cin": 0.15, "cin_cached": 0.003, "cout": 0.60, "key": "DEEPSEEK_API_KEY", "quota_channel": "deepseek-api"},
    "pro":     {"api": "deepseek-v4-pro",   "provider": "openai", "url": "https://api.deepseek.com/v1",
                    "cin": 0.15, "cin_cached": 0.003, "cout": 0.60, "key": "DEEPSEEK_API_KEY", "quota_channel": "deepseek-api"},
    "grok":    {"api": "grok-4.3",          "provider": "xai", "url": "https://api.x.ai/v1",
                    "cin": 1.25, "cin_cached": 0.20, "cout": 2.50,
                    "cin_long": 2.50, "cout_long": 5.00, "long_ctx_threshold": 200_000,
                    "search_call_usd": 0.005,
                    "key": "GROK_API_KEY", "quota_channel": "grok-api"},
    "grok-4.5": {"api": "grok-4.5",         "provider": "xai", "url": "https://api.x.ai/v1",
                    "cin": 2.00, "cin_cached": 0.30, "cout": 6.00,
                    "cin_long": 4.00, "cout_long": 12.00, "long_ctx_threshold": 200_000,
                    "search_call_usd": 0.005,
                    "key": "GROK_API_KEY", "quota_channel": "grok-api"},
    # $0 coding default. provider "agy_cli" is NOT an
    # HTTP provider — it is dispatched to call_agy_print() (subprocess to the
    # `agy` binary), never to call_openai/call_gemini. "key": "" is deliberate:
    # agy authenticates via its own CLI session (Google AI Pro subscription),
    # not an env-var API key — see the provider=="agy_cli" special case in
    # _worker_delegate_inner.
    # `api` is the model id EXACTLY as `agy models` prints it, and `effort` is
    # always None. Verified empirically 2026-07-29 against the live CLI: the
    # effort level is already baked into the model id (`-high`/`-medium`/`-low`),
    # and passing it separately is not merely redundant — for the Claude models
    # agy hard-errors with `--effort is not supported for model "..."`. One
    # uniform rule (full id, no --effort) is what actually works for all 11.
    "gemini-4-neon-high": {"api": "gemini-4-neon-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-neon-xhigh": {"api": "gemini-4-neon-xhigh", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-neon-medium": {"api": "gemini-4-neon-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-neon-low": {"api": "gemini-4-neon-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-carbon-high": {"api": "gemini-4-carbon-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-carbon-medium": {"api": "gemini-4-carbon-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-carbon-low": {"api": "gemini-4-carbon-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-helium-high": {"api": "gemini-helium-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-helium-xhigh": {"api": "gemini-helium-xhigh", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-helium-medium": {"api": "gemini-helium-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-helium-low": {"api": "gemini-helium-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-hydrogen-high": {"api": "gemini-4-hydrogen-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-hydrogen-xhigh": {"api": "gemini-4-hydrogen-xhigh", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-hydrogen-medium": {"api": "gemini-4-hydrogen-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-4-hydrogen-low": {"api": "gemini-4-hydrogen-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-pro-orchestrator-neon": {"api": "gemini-pro-orchestrator-neon", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-pro-orchestrator": {"api": "gemini-pro-orchestrator", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "claude-sonnet-5-5-low": {"api": "claude-sonnet-5-5-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "claude-sonnet-5-5-medium": {"api": "claude-sonnet-5-5-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "claude-sonnet-5-5-high": {"api": "claude-sonnet-5-5-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "claude-opus-5-5-low": {"api": "claude-opus-5-5-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "claude-opus-5-5-medium": {"api": "claude-opus-5-5-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "claude-opus-5-5-high": {"api": "claude-opus-5-5-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    # Retired 3.x / 4.6 ids kept for audit/ledger cost back-compat only
    "gemini-3.7-flash-high": {"api": "gemini-3.7-flash-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.7-flash-medium": {"api": "gemini-3.7-flash-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.7-flash-low": {"api": "gemini-3.7-flash-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.6-flash-high": {"api": "gemini-3.6-flash-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.6-flash-medium": {"api": "gemini-3.6-flash-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.6-flash-low": {"api": "gemini-3.6-flash-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.1-pro-high": {"api": "gemini-3.1-pro-high", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "gemini-3.1-pro-low": {"api": "gemini-3.1-pro-low", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gemini"},
    "claude-sonnet-4-6": {"api": "claude-sonnet-4-6", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "claude-opus-4-6-thinking": {"api": "claude-opus-4-6-thinking", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-claude"},
    "gpt-oss-120b-medium": {"api": "gpt-oss-120b-medium", "effort": None, "provider": "agy_cli", "url": "", "cin": 0.0, "cout": 0.0, "key": "", "quota_channel": "google-ai-pro-gpt"},
}

# Friendly aliases -> canonical key.
ALIASES = {
    "minimax": "minimax", "minimax-m3": "minimax", "m3": "minimax",
    "flash": "flash", "deepseek": "flash", "ds": "flash", "deepseek-v4": "flash",
    "deepseek-flash": "flash", "deepseek-v4-flash": "flash",
    "deepseek-v4.1-flash": "flash",
    "pro": "pro", "reasoner": "pro", "deepseek-pro": "pro", "deepseek-v4-pro": "pro",
    "grok": "grok", "grok-4.3": "grok", "grok4": "grok",
    "grok-4.5": "grok-4.5", "grok45": "grok-4.5", "grok4.5": "grok-4.5",
    # "agy"/"antigravity"/"gemini-flash" are NOT here: they are family aliases
    # resolved against the live catalog at call time (see FAMILY_ALIASES).
}

# ── Live agy catalog ────────────────────────────────────────────────────────
# Owner decree 2026-09-03: the router NEVER hardcodes which generation is
# current. Google ships a new Gemini flash every few weeks (3.6 → 3.7 → 3.8 in
# two months) and every pinned id is a manual edit waiting to happen — the
# owner had to notice 3.8 shipped and tell us. So the static MODELS table above
# is a pricing/floor table, not the answer to "which model is newest": that
# answer comes from what `agy models` serves right now. FAMILY_ALIASES resolve
# at call time, so a new generation is used the day it ships, no code edit.
AGY_CATALOG_CACHE = DATA_DIR / "agy_models.json"
AGY_CATALOG_TTL_S = 6 * 3600
AGY_CATALOG_TIMEOUT_S = 20

# gemini-[<version>-]<family>-<effort>, e.g. gemini-4-neon-high, gemini-helium-medium, gemini-3.8-flash-high.
AGY_GEMINI_ID_RE = re.compile(
    r"^gemini-(?:(\d+(?:\.\d+)*)-)?(neon|carbon|helium|hydrogen|flash|pro)-(xhigh|high|medium|low)$"
)
# Any live-served agy model id (gemini-*, claude-*, gpt-*), including orchestrators.
AGY_SERVED_ID_RE = re.compile(r"^(?:gemini|claude|gpt)-[a-z0-9._-]+$")

# Alias -> (family, effort), resolved against the live catalog on every call.
FAMILY_ALIASES = {
    # Gemini 4 family aliases (live catalog)
    "neon": ("neon", "high"),
    "gemini-neon": ("neon", "high"),
    "gemini-neon-xhigh": ("neon", "xhigh"),
    "gemini-neon-medium": ("neon", "medium"),
    "gemini-neon-low": ("neon", "low"),
    "carbon": ("carbon", "high"),
    "gemini-carbon": ("carbon", "high"),
    "gemini-carbon-medium": ("carbon", "medium"),
    "gemini-carbon-low": ("carbon", "low"),
    "helium": ("helium", "medium"),
    "gemini-helium": ("helium", "medium"),
    "gemini-helium-high": ("helium", "high"),
    "gemini-helium-xhigh": ("helium", "xhigh"),
    "gemini-helium-medium": ("helium", "medium"),
    "gemini-helium-low": ("helium", "low"),
    "hydrogen": ("hydrogen", "low"),
    "gemini-hydrogen": ("hydrogen", "low"),
    "gemini-hydrogen-high": ("hydrogen", "high"),
    "gemini-hydrogen-xhigh": ("hydrogen", "xhigh"),
    "gemini-hydrogen-medium": ("hydrogen", "medium"),
    "gemini-hydrogen-low": ("hydrogen", "low"),
    # Legacy aliases — resolve to 3.x flash/pro if served, else map cleanly to Gemini 4 tiers
    "agy": ("pro", "high"),
    "antigravity": ("pro", "high"),
    "gemini-pro": ("pro", "high"),
    "gemini-3-pro": ("pro", "high"),
    "gemini-pro-low": ("pro", "low"),
    "agy-flash": ("flash", "high"),
    "gemini-flash": ("flash", "high"),
    "gemini-flash-medium": ("flash", "medium"),
    "gemini-flash-low": ("flash", "low"),
}

# Legacy family -> ordered Gemini 4 fallback pairs when a live catalog no longer serves flash/pro.
_LEGACY_FAMILY_FALLBACKS: dict[str, tuple[tuple[str, str | None], ...]] = {
    "pro": (("neon", None), ("carbon", None)),
    "flash": (("helium", "medium"), ("hydrogen", None)),
}

# Static agy model IDs retained in MODELS for pricing/audit back-compat
# even after being dropped from the live agy catalog.
RETIRED_AGY_MODELS = {
    "gemini-3.8-flash-high",
    "gemini-3.8-flash-medium",
    "gemini-3.8-flash-low",
    "gemini-3.7-flash-high",
    "gemini-3.7-flash-medium",
    "gemini-3.7-flash-low",
    "gemini-3.6-flash-high",
    "gemini-3.6-flash-medium",
    "gemini-3.6-flash-low",
    "gemini-3.1-pro-high",
    "gemini-3.1-pro-low",
    "claude-sonnet-4-6",
    "claude-opus-4-6-thinking",
    "gpt-oss-120b-medium",
}

_MODEL_ID_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]+$")


def parse_agy_models(stdout: str) -> list[str]:
    """Model ids exactly as `agy models` prints them (first token of a data row).

    Supports both legacy tab-separated output (`<id>\\t<label>`) and newer
    space-padded output with carriage-return spinner prefixes (`\\r...\\r<id>  <label>`).
    """
    ids = []
    for raw_line in stdout.splitlines():
        # Strip terminal spinner frames before the last carriage return.
        line = raw_line.rsplit("\r", 1)[-1].strip()
        if not line:
            continue
        if "\t" in line:
            tok = line.split("\t", 1)[0].strip()
        elif "  " in line:
            tok = re.split(r"\s{2,}", line, maxsplit=1)[0].strip()
        else:
            continue
        if _MODEL_ID_TOKEN_RE.match(tok) and "-" in tok:
            ids.append(tok)
    return ids


def agy_quota_channel(model_id: str) -> str:
    """Which Google AI Pro sub-pool a served id bills against."""
    if model_id.startswith("claude-"):
        return "google-ai-pro-claude"
    if model_id.startswith("gpt-"):
        return "google-ai-pro-gpt"
    if model_id.startswith("gemini-"):
        return "google-ai-pro-gemini"
    return "google-ai-pro"


def register_agy_model(model_id: str) -> str:
    """Register a live-served agy id that the static table predates.

    Same spec as every other agy_cli entry ($0 on the subscription, dispatched
    to call_agy_print(), no env-var key, effort baked into the id), so a brand
    new generation is fully usable — cost math included — without a code edit.
    """
    if model_id not in MODELS:
        MODELS[model_id] = {"api": model_id, "effort": None, "provider": "agy_cli",
                            "url": "", "cin": 0.0, "cout": 0.0, "key": "",
                            "quota_channel": agy_quota_channel(model_id)}
    return model_id


def agy_served_models(max_age_s: int = AGY_CATALOG_TTL_S) -> list[str]:
    """Ids the live `agy` CLI serves, cached in the vault for max_age_s seconds.

    Never raises. An offline/absent CLI degrades to the last cached list, and
    an empty cache degrades to the static catalog at the call site — model
    resolution must not break because a subprocess is unavailable.

    Memoized per process (as a function attribute, `agy_served_models._memo`)
    so N resolutions in one run cost at most one `agy models` subprocess call,
    even when the cache write below silently fails (e.g. a read-only vault).
    The memo is keyed off the on-disk `fetched_at` value, not filesystem
    mtime (which can collide at second-level resolution when a cache file is
    rewritten twice quickly), so a test that rewrites the cache file directly
    is still honored, never served stale in-process data.
    """
    memo = agy_served_models.__dict__.setdefault(
        "_memo", {"path": None, "disk_fetched_at": None, "resolved_fetched_at": None, "models": None})
    cached: list[str] = []
    fetched_at = 0.0
    try:
        blob = json.loads(AGY_CATALOG_CACHE.read_text())
        cached = [str(m) for m in blob.get("models", [])]
        fetched_at = float(blob.get("fetched_at", 0.0))
    except (OSError, ValueError, TypeError):
        pass  # cold start or corrupt cache — refetch below
    if (memo["path"] == AGY_CATALOG_CACHE
            and memo["disk_fetched_at"] == fetched_at
            and (time.time() - memo["resolved_fetched_at"]) < max_age_s):
        return memo["models"]
    if cached and (time.time() - fetched_at) < max_age_s:
        memo.update(path=AGY_CATALOG_CACHE, disk_fetched_at=fetched_at,
                     resolved_fetched_at=time.time(), models=cached)
        return cached
    try:
        r = subprocess.run([_cli_bin("agy") or "agy", "models"], capture_output=True, text=True,
                           timeout=AGY_CATALOG_TIMEOUT_S, check=False)
        fresh = parse_agy_models(r.stdout) if r.returncode == 0 else []
    except (subprocess.TimeoutExpired, OSError):
        fresh = []
    if not fresh:
        return cached
    now = time.time()
    try:
        import tempfile
        AGY_CATALOG_CACHE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".agy-catalog-", suffix=".tmp",
                                         dir=str(AGY_CATALOG_CACHE.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                tmp_f.write(json.dumps({"fetched_at": now, "models": fresh}, indent=1) + "\n")
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(tmp_path, AGY_CATALOG_CACHE)
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
    except OSError:
        pass  # a read-only vault costs a cache, not a resolution
    memo.update(path=AGY_CATALOG_CACHE, disk_fetched_at=now, resolved_fetched_at=now, models=fresh)
    return fresh


def latest_agy_model(family: str = "helium", effort: str = "medium") -> str:
    """Highest-version gemini id of that family/effort the channel serves NOW.

    Version order is numeric per component (3.10 > 3.9, 4 > unversioned (0,)),
    not lexical. When a legacy family (`flash`/`pro`) is requested against a
    Gemini 4+ catalog that no longer serves `flash`/`pro`, maps transparently
    to the corresponding live tier (`helium`/`hydrogen` or `neon`/`carbon`).
    Falls back to the static catalog when the CLI and cache are both unavailable.
    """
    def _pick(ids, fam: str, eff: str) -> str:
        ranked = []
        for mid in ids:
            m = AGY_GEMINI_ID_RE.match(mid)
            if m and m.group(2) == fam and m.group(3) == eff:
                ver_str = m.group(1)
                ver = tuple(int(n) for n in ver_str.split(".")) if ver_str else (0,)
                ranked.append((ver, mid))
        return max(ranked)[1] if ranked else ""

    served = agy_served_models()
    if served:
        live = _pick(served, family, effort)
        if live:
            return register_agy_model(live)
        for fb_fam, fb_eff in _LEGACY_FAMILY_FALLBACKS.get(family, ()):
            live = _pick(served, fb_fam, fb_eff or effort)
            if live:
                return register_agy_model(live)

    static = _pick(list(MODELS), family, effort)
    if static:
        return static
    for fb_fam, fb_eff in _LEGACY_FAMILY_FALLBACKS.get(family, ()):
        static = _pick(list(MODELS), fb_fam, fb_eff or effort)
        if static:
            return static
    raise ValueError(f"no gemini {family}-{effort} model served by agy or in the catalog")


# Owner decree 2026-07-27: the free-quota Gemini API channel ("gemini",
# "gemini-lite", "gemma") is REMOVED, not silently remapped. It defeated the
# standing $0-first policy by being delegate_worker's default, 429'd
# constantly under the free quota, and silently auto-fell back to a PAID
# model without the caller asking (see CHANGELOG "Removed"). resolve_model()
# checks this FIRST and raises loudly — a caller must consciously switch to
# the new default ('agy') or an explicit paid model.
REMOVED_MODELS = {
    "gemini": "agy", "gemini-2.5-flash": "agy", "flash-gemini": "agy",
    "gemini-lite": "agy", "gemini-2.5-flash-lite": "agy", "lite": "agy",
    "gemma": "agy", "gemma-4": "agy", "gemma-4-31b-it": "agy", "gemma3": "agy",
}

# Copilot premium-request multipliers are NOT hardcoded: GitHub changes them
# without notice and exposes no API for them (live-checked 2026-07-19: the
# copilot_internal/v2/token exchange 404s for CLI tokens, and the docs table
# moves between pages). The table lives in <data>/copilot_multipliers.json,
# seeded below on first use; unknown models bill at "default" (1x) so a model
# rename can never silently look free. Ground truth per month comes from the
# GitHub billing API in `r cost` (needs gh 'user' scope).
COPILOT_MULTIPLIERS_SEED = {
    "_doc": (
        "Per-model Copilot premium-request multipliers (Pro plan). Edit freely; "
        "unknown models bill at 'default'. Source: docs.github.com Copilot "
        "billing pages (values verified 2026-07-18)."
    ),
    "default": 1,
    "models": {"gpt-5-mini": 0, "gpt-5": 1, "claude-sonnet-4.5": 1},
}


def copilot_premium_multiplier(model_name: str) -> float:
    path = DATA_DIR / "copilot_multipliers.json"
    try:
        if not path.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(COPILOT_MULTIPLIERS_SEED, indent=2) + "\n")
        data = json.loads(path.read_text())
        models = data.get("models", {})
        if model_name in models:
            return float(models[model_name])
        default = float(data.get("default", 1))
        logger.warning(f"⚠️  copilot model '{model_name}' not in {path.name} — billing {default:g}x premium")
        return default
    except Exception:  # noqa: BLE001
        logger.warning(f"⚠️  could not read {path} — billing 1x premium")
        return 1.0


ROUTER_DEFAULTS_SEED = {
    "worker_model": "gemini-helium-medium",
    "agent_model": "gemini-helium-medium",
    "research_model": "gemini-hydrogen-low",
}


def router_default(kind: str) -> str:
    path = DATA_DIR / "router_defaults.json"
    fallback = ROUTER_DEFAULTS_SEED.get(f"{kind}_model", "gemini-helium-medium")
    try:
        if not path.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(ROUTER_DEFAULTS_SEED, indent=2) + "\n")
        data = json.loads(path.read_text())
        val = data.get(f"{kind}_model")
        if isinstance(val, str) and val:
            return val
        return fallback
    except Exception:  # noqa: BLE001
        return fallback


DEFAULT_DELEGATION_POLICY: dict = {
    "enforce_layer2": True,
    "layer2_model": "sonnet",
    "allow_architect_as_reviewer_when_l1_exhausted": True,
    "worker_ladder": [
        {"channel": "agy", "model": "gemini-flash", "cost": "free"},
        {"channel": "agy", "model": "claude-sonnet-4-6", "cost": "free"},
        {"channel": "claude-cli", "model": "sonnet", "cost": "claude-subscription", "requires_env": "AI_ROUTER_ALLOW_CLAUDE_FALLBACK"},
    ],
    "never_auto": ["deepseek-*", "minimax*"],
    "probe_timeout_s": 25,
    "probe_cache_ttl_s": 300,
}


class QuotaExhaustedError(ValueError):
    """Raised when a channel/model's quota is exhausted or timed out."""


def load_delegation_policy() -> dict:
    """Read or create <vault>/data/delegation_policy.json with schema validation."""
    policy_path = _vault_root() / "data" / "delegation_policy.json"
    if not policy_path.exists():
        try:
            policy_path.parent.mkdir(parents=True, exist_ok=True)
            policy_path.write_text(json.dumps(DEFAULT_DELEGATION_POLICY, indent=2) + "\n")
        except Exception as e:
            logger.warning(f"⚠️  could not create default delegation policy at {policy_path}: {e}")
        return copy.deepcopy(DEFAULT_DELEGATION_POLICY)

    try:
        data = json.loads(policy_path.read_text())
        if not isinstance(data, dict):
            raise ValueError("delegation_policy must be a JSON object")

        required_keys = {
            "enforce_layer2", "layer2_model", "allow_architect_as_reviewer_when_l1_exhausted",
            "worker_ladder", "never_auto", "probe_timeout_s", "probe_cache_ttl_s",
        }
        if not required_keys.issubset(data.keys()):
            missing = required_keys - set(data.keys())
            raise ValueError(f"missing required keys: {missing}")

        if not isinstance(data["enforce_layer2"], bool):
            raise ValueError("enforce_layer2 must be a bool")
        if not isinstance(data["layer2_model"], str) or not data["layer2_model"].strip():
            raise ValueError("layer2_model must be a non-empty string")
        if not isinstance(data["allow_architect_as_reviewer_when_l1_exhausted"], bool):
            raise ValueError("allow_architect_as_reviewer_when_l1_exhausted must be a bool")
        if not isinstance(data["worker_ladder"], list):
            raise ValueError("worker_ladder must be a list")
        for rung in data["worker_ladder"]:
            if not isinstance(rung, dict) or "channel" not in rung or "model" not in rung or "cost" not in rung:
                raise ValueError(f"invalid worker_ladder rung: {rung}")
        if not isinstance(data["never_auto"], list):
            raise ValueError("never_auto must be a list")
        if not isinstance(data["probe_timeout_s"], (int, float)) or data["probe_timeout_s"] <= 0:
            raise ValueError("probe_timeout_s must be a positive number")
        if not isinstance(data["probe_cache_ttl_s"], (int, float)) or data["probe_cache_ttl_s"] < 0:
            raise ValueError("probe_cache_ttl_s must be non-negative")

        return data
    except Exception as err:
        logger.warning(f"⚠️  malformed delegation_policy.json at {policy_path} — falling back to in-memory defaults: {err}")
        return copy.deepcopy(DEFAULT_DELEGATION_POLICY)


def _parse_reset_duration(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r"resets\s+in\s+~?([0-9]+[a-zA-Z0-9_mshd]+)", text, re.I)
    if m:
        return m.group(1).strip()
    return None


def format_quota_exhausted(channel: str, model: str, resets_in: str | None = None) -> str:
    dur = f"~{resets_in}" if (resets_in and not resets_in.startswith("~")) else (resets_in or "~unknown")
    if channel == "agy":
        suffix = " (shared agy pool — do not retry in a loop)"
    else:
        suffix = f" (shared {channel} pool — do not retry in a loop)"
    return f"QUOTA_EXHAUSTED: {channel}/{model}, resets in {dur}{suffix}"


def _record_channel_quota_exhausted(channel: str, model: str, resets_in: str | None = None) -> None:
    probe_cache_path = _vault_root() / "data" / "quota_probe.json"
    data = {}
    if probe_cache_path.exists():
        try:
            data = json.loads(probe_cache_path.read_text())
        except Exception:
            data = {}
    data["probed_at"] = datetime.now(timezone.utc).isoformat()
    ladder = data.get("ladder") or []
    updated = False
    for rung in ladder:
        if rung.get("channel") == channel and (rung.get("model") == model or not model):
            rung["status"] = "exhausted"
            dur = f"~{resets_in}" if (resets_in and not resets_in.startswith("~")) else (resets_in or "~unknown")
            rung["detail"] = f"exhausted (observed during real dispatch, resets in {dur})"
            rung["resets_in"] = resets_in
            updated = True
    if not updated:
        dur = f"~{resets_in}" if (resets_in and not resets_in.startswith("~")) else (resets_in or "~unknown")
        ladder.append({
            "channel": channel,
            "model": model,
            "status": "exhausted",
            "detail": f"exhausted (observed during real dispatch, resets in {dur})",
            "resets_in": resets_in,
        })
    data["ladder"] = ladder
    if "router_side_note" not in data:
        data["router_side_note"] = "router-side accounting, not provider quota"
    try:
        probe_cache_path.parent.mkdir(parents=True, exist_ok=True)
        probe_cache_path.write_text(json.dumps(data, indent=2) + "\n")
    except Exception as e:
        logger.warning(f"Could not update quota_probe.json: {e}")


def _check_quota_before_dispatch(channel: str, model: str) -> None:
    """Consult cached probe as a fast-path before real dispatch."""
    policy = load_delegation_policy()
    ttl = policy.get("probe_cache_ttl_s", 300)
    probe_cache_path = _vault_root() / "data" / "quota_probe.json"
    if not probe_cache_path.exists():
        return
    try:
        data = json.loads(probe_cache_path.read_text())
        probed_at_str = data.get("probed_at")
        if not probed_at_str:
            return
        probed_at = datetime.fromisoformat(probed_at_str)
        if probed_at.tzinfo is None:
            probed_at = probed_at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - probed_at).total_seconds()
        if age > ttl:
            return
        for rung in data.get("ladder", []):
            if rung.get("channel") == channel and (rung.get("model") == model or not model):
                if rung.get("status") == "exhausted":
                    resets_in = rung.get("resets_in")
                    raise QuotaExhaustedError(format_quota_exhausted(channel, model, resets_in))
    except QuotaExhaustedError:
        raise
    except Exception as e:
        logger.warning(f"Error reading quota cache in _check_quota_before_dispatch: {e}")


def _probe_channel(channel: str, model: str, timeout_s: float) -> dict:
    """Run one-word probe for a channel/model via subprocess.run."""
    if channel == "agy":
        bin_path = _cli_bin("agy")
        if not bin_path:
            return {
                "channel": channel,
                "model": model,
                "status": "unknown",
                "detail": "missing binary",
                "resets_in": None,
            }
        cmd = [
            bin_path,
            "--model", model,
            "--prompt", "Reply with exactly the word ok and nothing else.",
            "--dangerously-skip-permissions",
        ]
    elif channel == "claude-cli":
        bin_path = _cli_bin("claude")
        if not bin_path:
            return {
                "channel": channel,
                "model": model,
                "status": "unknown",
                "detail": "missing binary",
                "resets_in": None,
            }
        cmd = [
            bin_path,
            "-p", "Reply with exactly the word ok and nothing else.",
            "--model", model,
        ]
    else:
        bin_path = _cli_bin(channel)
        if not bin_path:
            return {
                "channel": channel,
                "model": model,
                "status": "unknown",
                "detail": f"unknown channel or missing binary: {channel}",
                "resets_in": None,
            }
        cmd = [bin_path, "--model", model, "-p", "Reply with exactly the word ok and nothing else."]

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        combined = f"{res.stdout}\n{res.stderr}".strip()
        resets_in = _parse_reset_duration(combined)

        if res.returncode == 0 and "ok" in combined.lower():
            return {
                "channel": channel,
                "model": model,
                "status": "ok",
                "detail": "ok",
                "resets_in": None,
            }

        quota_indicators = ["quota", "exhausted", "rate limit", "429", "resource_exhausted"]
        if any(ind in combined.lower() for ind in quota_indicators) or resets_in:
            return {
                "channel": channel,
                "model": model,
                "status": "exhausted",
                "detail": f"exhausted{f' (resets in {resets_in})' if resets_in else ''}",
                "resets_in": resets_in,
            }

        return {
            "channel": channel,
            "model": model,
            "status": "unreachable",
            "detail": combined[:200] or f"error (exit code {res.returncode})",
            "resets_in": None,
        }

    except subprocess.TimeoutExpired:
        return {
            "channel": channel,
            "model": model,
            "status": "exhausted",
            "detail": "exhausted (inferred from probe timeout — flash does not report quota)",
            "resets_in": None,
        }
    except FileNotFoundError:
        return {
            "channel": channel,
            "model": model,
            "status": "unknown",
            "detail": "missing binary",
            "resets_in": None,
        }
    except Exception as e:
        return {
            "channel": channel,
            "model": model,
            "status": "unknown",
            "detail": str(e),
            "resets_in": None,
        }


def _compute_router_side_headroom(now_dt: datetime | None = None) -> dict:
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    today = now_dt.date()

    budgets_file = _vault_root() / "data" / "budgets.json"
    budgets = {}
    if budgets_file.exists():
        try:
            budgets = json.loads(budgets_file.read_text())
        except Exception as e:
            logger.warning(f"Could not read budgets.json: {e}")

    daily_token_caps = budgets.get("daily_token_budget", {})

    audit_file = _vault_root() / "data" / "audit.log"
    daily_tokens_count: dict[str, int] = {}
    if audit_file.exists():
        try:
            with audit_file.open("r") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    ts_local = _ts_local(rec.get("ts", ""), now_dt.tzinfo)
                    channel = rec.get("channel") or rec.get("quota_channel")
                    if ts_local is not None and ts_local.date() == today and channel and not rec.get("cached"):
                        c_in, c_out, c_cache = rec.get("in") or 0, rec.get("out") or 0, rec.get("cache") or 0
                        if channel.startswith("google-ai-pro"):
                            non_cached_in = c_in
                        else:
                            non_cached_in = max(0, c_in - c_cache)
                        run_tokens = non_cached_in + c_out
                        daily_tokens_count[channel] = daily_tokens_count.get(channel, 0) + run_tokens
        except Exception as e:
            logger.warning(f"Could not parse audit.log: {e}")

    headroom_data = {}
    channels = set(daily_token_caps.keys()) | set(daily_tokens_count.keys())
    for ch in sorted(channels):
        cap = daily_token_caps.get(ch)
        spent = daily_tokens_count.get(ch, 0)
        rem = (cap - spent) if cap is not None else None
        headroom_data[ch] = {
            "budget": cap,
            "spent": spent,
            "headroom": rem,
        }
    return headroom_data


def show_quota(fresh: bool = False, as_json: bool = False) -> None:
    policy = load_delegation_policy()
    cache_ttl = policy.get("probe_cache_ttl_s", 300)
    probe_timeout = policy.get("probe_timeout_s", 25)
    worker_ladder = policy.get("worker_ladder", [])
    cache_path = _vault_root() / "data" / "quota_probe.json"

    result = None
    if not fresh and cache_path.exists():
        try:
            data = json.loads(cache_path.read_text())
            probed_at_str = data.get("probed_at")
            if probed_at_str:
                probed_at = datetime.fromisoformat(probed_at_str)
                if probed_at.tzinfo is None:
                    probed_at = probed_at.replace(tzinfo=timezone.utc)
                age = (datetime.now(timezone.utc) - probed_at).total_seconds()
                if age < cache_ttl and "ladder" in data:
                    result = data
        except Exception as e:
            logger.warning(f"Could not read quota probe cache: {e}")

    if result is None:
        ladder_results = []
        for rung in worker_ladder:
            ch = rung.get("channel", "")
            mod = rung.get("model", "")
            # The ladder names a router alias (e.g. "gemini-flash"); the agy CLI only
            # recognizes the fully-qualified served model id, so resolve before probing
            # or every agy rung falsely reports "unreachable: model not recognized".
            probe_model = mod
            if ch == "agy":
                try:
                    probe_model = resolve_model(mod)
                except Exception:
                    probe_model = mod
            probe_res = _probe_channel(ch, probe_model, probe_timeout)
            probe_res["model"] = mod  # report back the policy's own alias, not the resolved id
            ladder_results.append(probe_res)

        headroom = _compute_router_side_headroom()
        result = {
            "probed_at": datetime.now(timezone.utc).isoformat(),
            "ladder": ladder_results,
            "router_side_headroom": headroom,
            "router_side_note": "router-side accounting, not provider quota",
        }
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(result, indent=2) + "\n")
        except Exception as e:
            logger.warning(f"Could not write quota probe cache: {e}")

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print("Quota probe results:")
        for item in result.get("ladder", []):
            ch = item.get("channel")
            mod = item.get("model")
            status = item.get("status")
            detail = item.get("detail", "")
            resets_in = item.get("resets_in")
            extra = f" (resets in {resets_in})" if resets_in else ""
            if detail and detail != status:
                print(f"  [{ch}/{mod}] {status}: {detail}{extra}")
            else:
                print(f"  [{ch}/{mod}] {status}{extra}")

        print("\n--- Router-side headroom (router-side accounting, not provider quota) ---")
        headroom = result.get("router_side_headroom", {})
        if not headroom:
            print("  (no channel budgets configured)")
        else:
            for ch, stats in headroom.items():
                budget = stats.get("budget")
                spent = stats.get("spent", 0)
                rem = stats.get("headroom")
                b_str = f"{budget:,}" if budget is not None else "(uncapped)"
                r_str = f"{rem:,}" if rem is not None else "(uncapped)"
                print(f"  {ch}: {spent:,} spent / {b_str} budget ({r_str} headroom)")

    any_ok = any(item.get("status") == "ok" for item in result.get("ladder", []))
    sys.exit(0 if any_ok else 3)


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _check_lock_stale(lock_path: Path) -> tuple[bool, str]:
    if not lock_path.exists():
        return False, ""
    try:
        data = json.loads(lock_path.read_text())
        if not isinstance(data, dict):
            return True, "corrupt JSON"
        pid = data.get("pid")
        if pid is not None and not _is_pid_running(pid):
            return True, f"PID {pid} is no longer running"
        acquired_at_str = data.get("acquired_at")
        if acquired_at_str:
            try:
                acq_dt = datetime.fromisoformat(acquired_at_str)
                if acq_dt.tzinfo is None:
                    acq_dt = acq_dt.replace(tzinfo=timezone.utc)
                age = (datetime.now(timezone.utc) - acq_dt).total_seconds()
                if age > 600:
                    return True, f"lock age {age:.1f}s > 600s"
            except Exception as e:
                return True, f"invalid acquired_at: {e}"
        return False, ""
    except Exception as e:
        return True, f"unreadable lock file: {e}"


@contextmanager
def dispatch_lock(channel: str, cost: str = "free", timeout_s: float = 5.0, poll_interval: float = 0.2):
    if cost != "free":
        yield
        return

    lock_path = _vault_root() / "data" / "dispatch.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    acquired = False

    while True:
        if lock_path.exists():
            stale, reason = _check_lock_stale(lock_path)
            if stale:
                logger.warning(f"⚠️  Breaking stale dispatch lock at {lock_path}: {reason}")
                try:
                    lock_path.unlink(missing_ok=True)
                except Exception:
                    pass

        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            payload = {
                "pid": os.getpid(),
                "acquired_at": datetime.now(timezone.utc).isoformat(),
            }
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f)
            acquired = True
            break
        except FileExistsError:
            pass
        except Exception as e:
            logger.warning(f"Error creating dispatch lock: {e}")

        if time.time() - t0 >= timeout_s:
            break
        time.sleep(poll_interval)

    if not acquired:
        current_pid = "unknown"
        try:
            current_pid = json.loads(lock_path.read_text()).get("pid", "unknown")
        except Exception:
            pass
        raise RuntimeError(f"DISPATCH_LOCKED: channel '{channel}' locked by PID {current_pid}; retry later")

    try:
        yield
    finally:
        try:
            if lock_path.exists():
                try:
                    data = json.loads(lock_path.read_text())
                    if data.get("pid") == os.getpid():
                        lock_path.unlink(missing_ok=True)
                except Exception:
                    lock_path.unlink(missing_ok=True)
        except Exception:
            pass


MODEL_PRICES_SEED = {
    "gemini-3.8-flash": {
        "in": 0.75, "out": 3.75, "cached_in": 0.075,
        "source": "https://ai.google.dev/gemini-api/docs/pricing",
        "fetched_at": "2026-09-04",
        "note": "standard tier, 'through 2026-12-31' pricing column",
    },
    "gemini-3.7-flash": {
        "in": 0.75, "out": 3.75, "cached_in": 0.075,
        "source": "https://ai.google.dev/gemini-api/docs/pricing",
        "fetched_at": "2026-09-04",
        "note": "standard tier, 'through 2026-12-31' pricing column",
    },
    "gemini-3.1-pro-preview": {
        "in": 2.00, "out": 12.00, "cached_in": 0.20,
        "source": "https://ai.google.dev/gemini-api/docs/pricing",
        "fetched_at": "2026-09-04",
        "note": ("no GA price exists for 3.1 Pro; recorded under the preview id. "
                 "Deliberately NOT matched by a live 'gemini-3.1-pro-<effort>' "
                 "call id (its suffix-stripped form is 'gemini-3.1-pro', which "
                 "does not equal this key) — a 3.1 Pro call gets no equiv rather "
                 "than a guessed price."),
    },
}

_EFFORT_SUFFIX_RE = re.compile(r"-(?:xhigh|high|medium|low)$")


def _price_row_id(model_id: str) -> str:
    """Strip the trailing -high/-medium/-low effort suffix agy model ids carry,
    e.g. 'gemini-3.8-flash-high' -> 'gemini-3.8-flash'."""
    return _EFFORT_SUFFIX_RE.sub("", model_id)


def compute_cost_equiv(model_id: str, quota_channel: str | None, pin: int | None,
                        pout: int | None, cache: int = 0) -> tuple[float | None, str | None]:
    """What the same token counts would have cost on the paid API, for a call
    that actually rode a $0 Google AI Pro subscription channel. Returns
    (None, None) — never a guess — when: the call was not on a
    'google-ai-pro*' channel, the token counts are unknown (pin/pout is
    None), or no price row matches the (suffix-stripped) model id. Prices
    live in DATA_DIR/model_prices.json only, seeded from MODEL_PRICES_SEED on
    first read (same pattern as copilot_multipliers.json/router_defaults.json)
    — never a price literal at a call site.
    """
    if not quota_channel or not quota_channel.startswith("google-ai-pro"):
        return None, None
    if pin is None or pout is None:
        return None, None
    row_id = _price_row_id(model_id)
    path = DATA_DIR / "model_prices.json"
    try:
        if not path.exists():
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(MODEL_PRICES_SEED, indent=2) + "\n")
        data = json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        data = MODEL_PRICES_SEED
    row = data.get(row_id)
    if not isinstance(row, dict):
        return None, None
    try:
        in_price = float(row["in"])
        out_price = float(row["out"])
        cached_price = float(row.get("cached_in", in_price))
    except (KeyError, TypeError, ValueError):
        return None, None
    cache = cache or 0
    cached_slice = min(cache, pin)
    uncached_slice = max(pin - cached_slice, 0)
    cost = uncached_slice / 1e6 * in_price + cached_slice / 1e6 * cached_price + pout / 1e6 * out_price
    return round(cost, 6), row_id



def is_channel_enabled(channel: str) -> bool:
    env_disabled = os.environ.get("AI_ROUTER_DISABLE_CHANNELS", "")
    if channel in [c.strip() for c in env_disabled.split(",") if c.strip()]:
        return False
    channels_json = DATA_DIR / "channels.json"
    if not channels_json.exists():
        return True
    try:
        import json
        data = json.loads(channels_json.read_text())
        if channel in data:
            return bool(data[channel].get("enabled", True))
    except Exception:  # noqa: BLE001, S110
        pass
    return True

def get_model_channel(model: str) -> str:
    spec = MODELS.get(resolve_model(model))
    if not spec:
        return model
    qc = spec.get("quota_channel", "")
    if qc.endswith("-api"):
        return qc[:-4]
    return qc



DEEPSEEK_PEAK_WINDOWS_UTC = [(1, 4), (6, 10)]
DEEPSEEK_OFF_PEAK_MULTIPLIER = 2

_DEEPSEEK_PEAK_WARNED = False


def deepseek_is_peak(dt_utc: datetime) -> bool:
    if dt_utc.weekday() >= 5:
        return False
    return any(start <= dt_utc.hour < end for start, end in DEEPSEEK_PEAK_WINDOWS_UTC)


def _warn_if_deepseek_peak(model: str) -> None:
    global _DEEPSEEK_PEAK_WARNED
    if _DEEPSEEK_PEAK_WARNED:
        return
    if model not in ("flash", "pro", "deepseek-v4-flash", "deepseek-v4-pro", "deepseek"):
        return
    if deepseek_is_peak(datetime.now(timezone.utc)):
        print(f"⚠️ DeepSeek peak window — off-peak price is {DEEPSEEK_OFF_PEAK_MULTIPLIER}× cheaper", file=sys.stderr)
        _DEEPSEEK_PEAK_WARNED = True

KNOWN_LITERAL_PAID_IDS = {
    "minimax", "minimax-m3",
    "flash", "deepseek-flash", "deepseek-v4-flash", "deepseek-v4.1-flash", "deepseek",
    "pro", "deepseek-v4-pro",
    "grok", "grok-4.3",
    "grok-4.5", "grok45", "grok4.5",
}

def resolve_model(name: str) -> str:
    key = name.strip().lower()
    if key in REMOVED_MODELS:
        suggestion = REMOVED_MODELS[key]
        raise ValueError(
            f"model '{key}' was removed from the router: "
            f"free-quota Gemini flash truncates files and "
            f"silently overrode the agy default). Use '{suggestion}'."
        )
    if key in FAMILY_ALIASES:
        # Newest generation of that family, live — checked before MODELS so a
        # static entry can never shadow a family alias.
        return latest_agy_model(*FAMILY_ALIASES[key])
    if key in MODELS:
        _warn_if_deepseek_peak(key)
        return key
    resolved = ALIASES.get(key)
    if resolved is None:
        if AGY_SERVED_ID_RE.match(key) and key in agy_served_models():
            # A generation newer than this file: the channel serves it, so it
            # is a real model, not a typo. Register instead of rejecting.
            return register_agy_model(key)
        known = sorted(set(MODELS.keys()) | set(ALIASES.keys()) | set(FAMILY_ALIASES.keys()))
        raise ValueError(f"unknown model '{name}'. Known: {', '.join(known)}")

    # Refuse bare alias to paid model
    if resolved in MODELS:
        spec = MODELS[resolved]
        if spec.get("cin", 0) > 0 or spec.get("cout", 0) > 0:
            if key not in KNOWN_LITERAL_PAID_IDS:
                raise ValueError(f"PAID_MODEL_REFUSED: alias '{name.strip()}' resolves to paid '{resolved}'; pass the id explicitly")

    _warn_if_deepseek_peak(resolved)
    return resolved


def load_env():
    """Layered secrets (rule 035): shared keys first, this project's own second.

    A variable that is already in the real environment WINS over both files —
    standard dotenv `override=False` semantics. The old code stomped os.environ
    unconditionally, which made the vault the only possible source of, say,
    POSTGRES_DSN: every `load_env()` deep inside `ingest()`/`cmd_search()` undid
    whatever the caller had exported. That is why the RAG tests could not be
    isolated from the live database (T-151) — no fixture can outlive a callee
    that re-reads the vault. Layering between the two FILES is unaffected: keys
    the shared file just set are not "pre-existing", so the project file still
    overrides them.
    """
    preexisting = set(os.environ)
    for f in (AGENT_PROJECTS / "_shared" / "secrets" / ".env", SECRETS_DIR / ".env"):
        if not f.exists():
            continue
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                if k in preexisting:
                    continue
                os.environ[k] = v.strip()   # project secrets override shared

    if "HF_HOME" not in os.environ:
        rag_hf = AGENT_PROJECTS / "_memory" / "rag" / "hf_cache"
        try:
            rag_hf.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        os.environ["HF_HOME"] = str(rag_hf)


def project_info():
    """Best-effort (project, commit) for the CWD where `amir router` was invoked."""
    cwd = os.getcwd()
    def git(*a):
        try:
            r = subprocess.run(["git", *a], cwd=cwd, capture_output=True,  # noqa: PLW1510
                               text=True, timeout=GIT_TIMEOUT)
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            return ""
    remote = git("config", "--get", "remote.origin.url")
    project = remote.rstrip("/").split("/")[-1].removesuffix(".git") if remote else ""
    if not project:
        top = git("rev-parse", "--show-toplevel")
        project = os.path.basename(top) if top else os.path.basename(cwd)
    return (project or os.path.basename(cwd), git("rev-parse", "--short", "HEAD") or None)


def _now_local() -> dt.datetime:
    """Current instant as an aware datetime in the machine's local zone.

    A seam so budget-window tests can pin "now" instead of having to wait for a
    real month boundary to expose an off-by-a-month bucketing bug.
    """
    return dt.datetime.now().astimezone()


def _ts_local(ts: str, tz: dt.tzinfo | None = None) -> dt.datetime | None:
    """Audit-log timestamp as an aware datetime in `tz` (local when omitted).

    Rows are normally stamped with the writer's own UTC offset, but the ledger
    also collects rows stamped in another zone (UTC from a container, an
    imported ledger). Bucketing those by string prefix files them under the
    wrong month or day — and around a month boundary that silently zeroes the
    very spend a cap exists to abort on.
    """
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(tz)


def show_audit():
    print(AUDIT.read_text().rstrip() if AUDIT.exists() else "(no audit.log yet)")


def check_budget(project: str, session: str, estimate_cost: float = 0.0, print_estimate: bool = False, model_spec: dict | None = None):
    has_budgets = BUDGETS.exists()
    if not has_budgets:
        if not print_estimate:
            logger.info("⚠️  no budgets.json — spend uncapped")
        budgets = {}
    else:
        try:
            budgets = json.loads(BUDGETS.read_text())
            if not budgets and not print_estimate:
                logger.info("⚠️  no budgets.json — spend uncapped")
        except Exception:  # noqa: BLE001
            if not print_estimate:
                logger.info("⚠️  budgets.json is invalid JSON — spend uncapped")
            budgets = {}

    monthly_cap = budgets.get("monthly_usd")
    weekly_cap = budgets.get("weekly_usd")
    session_cap = budgets.get("per_session_usd")
    project_caps = budgets.get("per_project_monthly_usd", {})
    project_cap = project_caps.get(project) if project else None

    now = _now_local()
    month_str = now.strftime("%Y-%m")
    today = now.date()
    week_ago = now - dt.timedelta(days=7)
    undated = 0

    spent_month = 0.0
    spent_week = 0.0
    spent_session = 0.0
    spent_project = 0.0
    spent_premium = 0
    copilot_monthly = budgets.get("copilot_premium_requests_month")
    daily_calls_count = {}
    daily_tokens_count = {}
    daily_cache_count = {}

    if AUDIT.exists():
        with AUDIT.open("r") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001, S112
                    continue
                
                ts_local = _ts_local(rec.get("ts", ""), now.tzinfo)
                channel = rec.get("quota_channel")
                if ts_local is None:
                    undated += 1

                # Cache HITs never reached the provider — they consume no quota.
                if ts_local is not None and ts_local.date() == today and channel and not rec.get("cached"):
                    daily_calls_count[channel] = daily_calls_count.get(channel, 0) + 1
                    c_in, c_out, c_cache = rec.get("in") or 0, rec.get("out") or 0, rec.get("cache") or 0
                    if channel.startswith("google-ai-pro"):
                        non_cached_in = c_in
                    else:
                        non_cached_in = max(0, c_in - c_cache)
                    run_tokens = non_cached_in + c_out
                    daily_tokens_count[channel] = daily_tokens_count.get(channel, 0) + run_tokens
                    daily_cache_count[channel] = daily_cache_count.get(channel, 0) + c_cache

                cost = rec.get("cost_usd", 0.0)
                if not cost:
                    continue

                if ts_local is not None and ts_local.strftime("%Y-%m") == month_str:
                    spent_month += cost
                    spent_premium += rec.get("premium_requests", 0)
                    if project and rec.get("project") == project:
                        spent_project += cost
                if ts_local is not None and ts_local >= week_ago:
                    spent_week += cost
                if session and rec.get("session") == session:
                    spent_session += cost

    # An unreadable ts means that row sits in no window at all; a cap must not
    # be lowered by rows it cannot see without saying so.
    if undated and not print_estimate:
        logger.warning(f"⚠️  {undated} audit row(s) have an unreadable ts — excluded from every spend window")

    if print_estimate:
        print("  Current month spend vs caps:")
        if monthly_cap is not None:
            print(f"    monthly_usd: ${spent_month:.6f} / ${monthly_cap:.2f}")
        else:
            print(f"    monthly_usd: ${spent_month:.6f} / (uncapped)")
        
        print("  Other caps:")
        if weekly_cap is not None:
            print(f"    weekly_usd : ${spent_week:.6f} / ${weekly_cap:.2f}")
        else:
            print(f"    weekly_usd : ${spent_week:.6f} / (uncapped)")
            
        if copilot_monthly is not None:
            print(f"    copilot_premium: {spent_premium} / {copilot_monthly}")
            
        if session:
            if session_cap is not None:
                print(f"    session_usd: ${spent_session:.6f} / ${session_cap:.2f}")
            else:
                print(f"    session_usd: ${spent_session:.6f} / (uncapped)")
                
        daily_calls_caps = budgets.get("daily_calls", {})
        if daily_calls_count or daily_calls_caps:
            print("  Daily calls vs caps:")
            for ch in set(list(daily_calls_count.keys()) + list(daily_calls_caps.keys())):
                count = daily_calls_count.get(ch, 0)
                cap = daily_calls_caps.get(ch)
                if cap is not None:
                    print(f"    {ch}: {count} / {cap}")
                else:
                    print(f"    {ch}: {count} / (uncapped)")

        daily_token_caps_cfg = budgets.get("daily_token_budget", {})
        weekly_quotas_cfg = budgets.get("weekly_token_quota", {})
        fractions_cfg = budgets.get("daily_quota_fraction", {})
        all_channels = sorted(set(list(daily_tokens_count.keys()) + list(daily_token_caps_cfg.keys()) + list(weekly_quotas_cfg.keys())))
        if daily_tokens_count or daily_token_caps_cfg or weekly_quotas_cfg:
            print("  Daily tokens vs caps:")
            for ch in all_channels:
                spent = daily_tokens_count.get(ch, 0)
                cap = daily_token_caps_cfg.get(ch)
                if cap is None and ch.startswith("google-ai-pro"):
                    weekly_data = weekly_quotas_cfg.get(ch)
                    if weekly_data and "tokens" in weekly_data:
                        fraction = fractions_cfg.get(ch, 0.15)
                        cap = int(fraction * weekly_data["tokens"])
                    else:
                        cap = DEFAULT_DAILY_TOKEN_BUDGET
                cache_tokens = daily_cache_count.get(ch, 0)
                cache_suffix = f" (cache: {cache_tokens:,})" if cache_tokens else ""
                if cap is not None:
                    print(f"    {ch}: {spent:,} / {cap:,}{cache_suffix}")
                else:
                    print(f"    {ch}: {spent:,} / (uncapped){cache_suffix}")

        sys.exit(0)

    # Apply estimate to actual spend
    spent_month += estimate_cost
    spent_week += estimate_cost
    if session:
        spent_session += estimate_cost
    if project:
        spent_project += estimate_cost

    def _check(name, spent, cap):
        if cap is not None:
            if spent > cap:
                if model_spec and model_spec.get("cin") == 0 and model_spec.get("cout") == 0:
                    logger.warning(f"⚠️  BUDGET WARNING: {name} cap exceeded (${spent:.6f} > ${cap:.2f}) but proceeding because model is FREE.")
                else:
                    sys.exit(f"❌ BUDGET ABORT: {name} cap exceeded (${spent:.6f} > ${cap:.2f})")
            elif spent >= cap * 0.8:
                logger.warning(f"⚠️  BUDGET WARNING: {name} spend at ${spent:.6f} (cap: ${cap:.2f})")

    _check("monthly_usd", spent_month, monthly_cap)
    _check("weekly_usd", spent_week, weekly_cap)
    if project:
        _check(f"per_project_monthly_usd[{project}]", spent_project, project_cap)
    if session:
        _check("per_session_usd", spent_session, session_cap)

    # Check quota channel daily call caps
    daily_calls_caps = budgets.get("daily_calls", {})
    current_channel = model_spec.get("quota_channel") if model_spec else None
    if current_channel:
        cap = daily_calls_caps.get(current_channel)
        count = daily_calls_count.get(current_channel, 0) + 1
        if cap is not None:
            if count > cap:
                sys.exit(f"❌ BUDGET ABORT: daily call cap exceeded for {current_channel} ({count} > {cap})")
            elif count >= cap * 0.8:
                logger.warning(f"⚠️  BUDGET WARNING: {current_channel} daily calls at {count} (cap: {cap})")

    # T-960: daily per-channel TOKEN cap — the real fix for the 2026-09-06
    # quota loss (a single conversation growing unbounded, not call COUNT).
    daily_token_caps = budgets.get("daily_token_budget", {})
    weekly_quotas = budgets.get("weekly_token_quota", {})
    fractions = budgets.get("daily_quota_fraction", {})
    if current_channel:
        token_cap = daily_token_caps.get(current_channel)
        weekly_quota_source = "manual override" if token_cap is not None else None
        fraction = fractions.get(current_channel, 0.15)
        if token_cap is None and current_channel.startswith("google-ai-pro"):
            weekly_data = weekly_quotas.get(current_channel)
            if weekly_data and "tokens" in weekly_data:
                token_cap = int(fraction * weekly_data["tokens"])
                weekly_quota_source = f"calibrated {weekly_data.get('calibrated_at', 'unknown date')}"
            else:
                token_cap = DEFAULT_DAILY_TOKEN_BUDGET
                weekly_quota_source = "uncalibrated default"
                if not print_estimate:
                    logger.warning(
                        f"⚠️  TOKEN BUDGET WARN: {current_channel} missing weekly calibration — falling back to {token_cap:,} cap"
                    )
        tokens_spent_today = daily_tokens_count.get(current_channel, 0)
        if token_cap is not None:
            if tokens_spent_today > token_cap:
                reset_at = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                sys.exit(
                    f"❌ TOKEN BUDGET ABORT: daily token budget exceeded for {current_channel}. "
                    f"non-cached spent: {tokens_spent_today:,} > cap: {token_cap:,}. "
                    f"Fraction: {fraction}, weekly quota source: {weekly_quota_source}. "
                    f"Cache tokens excluded. "
                    f"Resets at {reset_at.strftime('%Y-%m-%d %H:%M %Z')}."
                )
            elif tokens_spent_today >= token_cap * 0.8:
                logger.warning(
                    f"⚠️  TOKEN BUDGET WARNING: {current_channel} daily tokens at "
                    f"{tokens_spent_today:,} (cap: {token_cap:,})"
                )

    if copilot_monthly is not None:
        if spent_premium > copilot_monthly:
            sys.exit(f"❌ BUDGET ABORT: copilot premium requests cap exceeded ({spent_premium} > {copilot_monthly})")
        elif spent_premium >= copilot_monthly * 0.8:
            logger.warning(f"⚠️  BUDGET WARNING: copilot premium requests at {spent_premium} (cap: {copilot_monthly})")


def show_cost(since: str | None = None, by: str = "model"):
    if not AUDIT.exists():
        print("(no audit.log yet)")
        return

    import collections
    groups = collections.defaultdict(lambda: {
        "calls": 0, "cached_hits": 0, "in_tokens": 0, "out_tokens": 0,
        "cache_tokens": 0, "cost_usd": 0.0, "has_tokens": False
    })

    malformed = 0
    copilot_premium_month = 0
    now = _now_local()
    today_str = now.strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")
    today_channel_calls = collections.defaultdict(int)
    with AUDIT.open("r") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001
                malformed += 1
                continue

            ts = rec.get("ts", "")
            ts_local = _ts_local(ts, now.tzinfo)
            day_str = ts_local.strftime("%Y-%m-%d") if ts_local is not None else ts[:10]
            channel = rec.get("quota_channel")
            if ts_local is not None and ts_local.strftime("%Y-%m") == month_str:
                copilot_premium_month += rec.get("premium_requests", 0)

            if day_str == today_str and channel and not rec.get("cached"):
                today_channel_calls[channel] += 1
            if since and day_str < since:
                continue

            if by == "day":
                group_val = day_str
            elif by == "model":
                group_val = rec.get("model_asked") or rec.get("model")
            else:
                group_val = rec.get(by)
            
            group_val = str(group_val) if group_val is not None else ""
            if not group_val:
                group_val = "(none)"

            g = groups[group_val]
            g["calls"] += 1
            if rec.get("cached"):
                g["cached_hits"] += 1

            g["cost_usd"] += rec.get("cost_usd", 0.0)

            if rec.get("mode") != "worker" and "in" in rec:
                g["has_tokens"] = True
                g["in_tokens"] += rec.get("in", 0)
                g["out_tokens"] += rec.get("out", 0)
                g["cache_tokens"] += rec.get("cache", 0)

    def fmt_int(v, has_tokens):
        return str(v) if has_tokens else ""

    def fmt_hit_rate(cache, in_tok, has_tokens):
        if not has_tokens or in_tok == 0:
            return ""
        return f"{cache / in_tok * 100:.1f}%"

    rows = []
    tot = {
        "calls": 0, "cached_hits": 0, "in_tokens": 0, "out_tokens": 0,
        "cache_tokens": 0, "cost_usd": 0.0, "has_tokens": False
    }

    for k, g in sorted(groups.items()):
        if g["has_tokens"]:
            tot["has_tokens"] = True
            tot["in_tokens"] += g["in_tokens"]
            tot["out_tokens"] += g["out_tokens"]
            tot["cache_tokens"] += g["cache_tokens"]
        tot["calls"] += g["calls"]
        tot["cached_hits"] += g["cached_hits"]
        tot["cost_usd"] += g["cost_usd"]

        rows.append([
            k,
            str(g["calls"]),
            str(g["cached_hits"]),
            fmt_int(g["in_tokens"], g["has_tokens"]),
            fmt_int(g["out_tokens"], g["has_tokens"]),
            fmt_int(g["cache_tokens"], g["has_tokens"]),
            fmt_hit_rate(g["cache_tokens"], g["in_tokens"], g["has_tokens"]),
            f"{g['cost_usd']:.6f}"
        ])

    rows.append([
        "TOTAL",
        str(tot["calls"]),
        str(tot["cached_hits"]),
        fmt_int(tot["in_tokens"], tot["has_tokens"]),
        fmt_int(tot["out_tokens"], tot["has_tokens"]),
        fmt_int(tot["cache_tokens"], tot["has_tokens"]),
        fmt_hit_rate(tot["cache_tokens"], tot["in_tokens"], tot["has_tokens"]),
        f"{tot['cost_usd']:.6f}"
    ])

    headers = ["group", "calls", "cached_hits", "in_tokens", "out_tokens", "cache_tokens", "hit_rate", "cost_usd"]
    widths = [max(len(str(item)) for item in col) for col in zip(headers, *rows)]

    def fmt_row(r):
        res = [r[0].ljust(widths[0])]
        for item, w in zip(r[1:], widths[1:]):
            res.append(item.rjust(w))
        return "  ".join(res)

    print(fmt_row(headers))
    print("  ".join("-" * w for w in widths))
    for r in rows[:-1]:
        print(fmt_row(r))
    print("  ".join("-" * w for w in widths))
    print(fmt_row(rows[-1]))

    if today_channel_calls:
        caps = {}
        if BUDGETS.exists():
            try:
                caps = json.loads(BUDGETS.read_text()).get("daily_calls", {})
            except Exception:  # noqa: BLE001, S110
                pass
        print(f"\ntoday's calls per quota channel ({today_str}):")
        for ch in sorted(today_channel_calls):
            cap = caps.get(ch)
            print(f"  {ch}: {today_channel_calls[ch]}" + (f" / {cap}" if cap is not None else " / (uncapped)"))

    if malformed > 0:
        print(f"\nskipped {malformed} malformed lines")
        
    if copilot_premium_month > 0:
        print(f"\nCopilot premium requests (this month): {copilot_premium_month:g} (ledger estimate; multipliers from copilot_multipliers.json)")
        billed = _github_copilot_billed_this_month()
        if billed is None:
            print("  GitHub-billed Copilot overage: unavailable (run: gh auth refresh -h github.com -s user)")
        elif billed <= 0:
            print("  GitHub-billed Copilot overage: $0.00 (still inside the monthly quota — the API itemizes overage only)")
        else:
            print(f"  GitHub-billed Copilot overage this month: ${billed:.2f} ⚠️  premium quota exceeded — update copilot_multipliers.json if this surprises you")


def _github_copilot_billed_this_month():
    """Net USD GitHub actually billed for Copilot this month, or None.

    There is no public API for premium-request *counts* or multipliers on a
    personal plan (live-checked 2026-07-19: seat_info / copilot usage are
    org-only and 404 without an org; the internal token exchange rejects CLI
    tokens). The billing-usage endpoint only itemizes *overage* — within the
    monthly premium quota it nets to $0. So a non-zero value here means the
    quota was exceeded and real money is being spent: the independent signal
    worth surfacing next to the ledger estimate. Needs gh with the 'user'
    scope; returns None (never raises) when unavailable.
    """
    try:
        login = subprocess.run(["gh", "api", "user", "--jq", ".login"],  # noqa: PLW1510
                               capture_output=True, text=True, timeout=10)
        if login.returncode != 0 or not login.stdout.strip():
            return None
        now = dt.datetime.now()  # noqa: DTZ005
        r = subprocess.run(  # noqa: PLW1510
            ["gh", "api", f"users/{login.stdout.strip()}/settings/billing/usage?year={now.year}&month={now.month}"],
            capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            return None
        net = 0.0
        for item in json.loads(r.stdout).get("usageItems", []):
            if "copilot" in str(item.get("product", "")).lower():
                net += float(item.get("netAmount", 0) or 0)
        return net
    except Exception:  # noqa: BLE001
        return None


# ---- conversation memory -----------------------------------------------------
def load_history(session: str) -> list:
    f = SESSIONS / f"{session}.json"
    return json.loads(f.read_text()) if f.exists() else []


def save_history(session: str, history: list):
    SESSIONS.mkdir(parents=True, exist_ok=True)
    (SESSIONS / f"{session}.json").write_text(json.dumps(history, ensure_ascii=False, indent=1))


WORKER_SESSIONS = DATA_DIR / "worker_sessions.json"

def _load_worker_sessions() -> dict:
    if not WORKER_SESSIONS.exists():
        return {}
    try:
        return json.loads(WORKER_SESSIONS.read_text())
    except Exception:
        return {}

def _prune_worker_sessions(sessions: dict) -> dict:
    now = time.time()
    return {k: v for k, v in sessions.items() if now - v.get("ts", 0) <= 86400}

def _save_worker_sessions(sessions: dict):
    pruned = _prune_worker_sessions(sessions)
    WORKER_SESSIONS.parent.mkdir(parents=True, exist_ok=True)
    WORKER_SESSIONS.write_text(json.dumps(pruned, indent=1) + "\n")

def _get_session_conversation(session_key: str) -> str | None:
    return _load_worker_sessions().get(session_key, {}).get("conversation_id")

def _set_session_conversation(session_key: str, conversation_id: str):
    sessions = _load_worker_sessions()
    sessions[session_key] = {"conversation_id": conversation_id, "ts": time.time()}
    _save_worker_sessions(sessions)

def _clear_worker_session(session_key: str | None = None):
    if session_key is None:
        WORKER_SESSIONS.write_text("{}\n")
    else:
        sessions = _load_worker_sessions()
        if session_key in sessions:
            sessions.pop(session_key)
            _save_worker_sessions(sessions)


# ---- exact-hash cache (playbook #13 — deterministic only, no semantic cache) --
def _norm(s):
    if not s:
        return ""
    return " ".join(unicodedata.normalize("NFC", s).split())


def cache_make_key(model, system, prompt, max_output_tokens):
    raw = f"{model}\x00{_norm(system)}\x00{_norm(prompt)}\x00{max_output_tokens}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _cache_conn():
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(CACHE, timeout=SQLITE_TIMEOUT)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, model TEXT,"
                " prompt TEXT, response TEXT, created TEXT, hits INTEGER DEFAULT 0)")
    return con


def cache_get(key):
    try:
        con = _cache_conn()
        row = con.execute("SELECT response FROM cache WHERE key=?", (key,)).fetchone()
        if row:
            con.execute("UPDATE cache SET hits=hits+1 WHERE key=?", (key,))
            con.commit()
        con.close()
        return row[0] if row else None
    except Exception:  # noqa: BLE001
        return None      # fail-open: cache never breaks a call


def cache_put(key, model, prompt, response):
    try:
        con = _cache_conn()
        con.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?,?,0)",
                    (key, model, prompt, response,
                     dt.datetime.now().astimezone().isoformat(timespec="seconds")))
        con.commit()
        con.close()
        cache_prune()
    except Exception:  # noqa: BLE001, S110
        pass


def cache_prune():
    try:
        con = _cache_conn()
        rows_before = con.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        
        now = dt.datetime.now().astimezone()
        cutoff = (now - dt.timedelta(days=CACHE_MAX_AGE_DAYS)).isoformat(timespec="seconds")
        con.execute("DELETE FROM cache WHERE created < ?", (cutoff,))
        
        con.execute("DELETE FROM cache WHERE key IN ("
                    "SELECT key FROM cache ORDER BY created DESC LIMIT -1 OFFSET ?"
                    ")", (CACHE_MAX_ROWS,))
        
        con.commit()
        rows_after = con.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        con.close()
        return rows_before, rows_after
    except Exception:  # noqa: BLE001
        return -1, -1


def _write_audit(model, echoed, rid, session, project, commit, pin, pout,
                  cache, cost, dt_s, cached=False, via=None, cache_miss=None,
                  web_search_calls=None, cost_usd_equiv=None,
                  cost_equiv_basis=None):
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "model_asked": model, "model_echoed": echoed, "id": rid,
        "session": session or None, "project": project, "commit": commit,
        "in": pin, "out": pout, "cache": cache,
        "cost_usd": round(cost, 6), "latency_s": round(dt_s, 2),
        "cached": cached,
    }
    # For standalone delegate, use MODELS quota channel if not explicitly provided
    q_channel = MODELS.get(model, {}).get("quota_channel") if model in MODELS else None
    if q_channel:
        rec["quota_channel"] = q_channel

    if via is not None:
        rec["via"] = via
    if cache_miss is not None:
        rec["cache_miss"] = cache_miss
    if web_search_calls is not None:
        rec["web_search_calls"] = web_search_calls
    if cost_usd_equiv is not None:
        rec["cost_usd_equiv"] = cost_usd_equiv
    if cost_equiv_basis is not None:
        rec["cost_equiv_basis"] = cost_equiv_basis
    with AUDIT.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")


# ---- provider calls ----------------------------------------------------------
def call_openai(spec, key, history, system, max_output_tokens: int = 8192):
    msgs = ([{"role": "system", "content": system}] if system else []) + history
    r = _post_with_retry(spec["api"], f"{spec['url']}/chat/completions",
                         headers={"Authorization": f"Bearer {key}"},
                         json={"model": spec["api"], "messages": msgs, "max_tokens": max_output_tokens})
    d = r.json()
    try:
        content = d["choices"][0]["message"]["content"]
    except (KeyError, IndexError):
        raise ProviderError(spec["api"], 200, "malformed response: missing choices[0].message.content")
    u = d.get("usage", {})
    
    # Priority: DeepSeek explicit prompt_cache_hit_tokens, fallback to OpenAI compat field
    cache_hit = u.get("prompt_cache_hit_tokens")
    if cache_hit is not None:
        cache = cache_hit
        cache_miss = u.get("prompt_cache_miss_tokens")
    else:
        cache = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        cache_miss = None

    return (content, d.get("model"), d.get("id"),
            u.get("prompt_tokens", 0), u.get("completion_tokens", 0),
            cache, cache_miss)


def call_gemini(spec, key, history, system, max_output_tokens: int = 8192):
    # Deliberately kept even though no MODELS entry registers provider
    # "gemini" today (the free-quota entry was removed;
    # gemini/gemini-lite/gemma entries). A future PAID Gemini API model can
    # still register with provider "gemini" and reuse this function — do not
    # "clean up" this plumbing.
    # Gemini roles: user / model. Map our history (user/assistant) accordingly.
    contents = [{"role": "model" if m["role"] == "assistant" else "user",
                 "parts": [{"text": m["content"]}]} for m in history]
    body = {"contents": contents, "generationConfig": {"maxOutputTokens": max_output_tokens}}
    if system:
        if spec["api"].startswith("gemma") and contents:
            # Gemma models reject systemInstruction; fold it into the first user turn
            contents[0]["parts"][0]["text"] = system + "\n\n" + contents[0]["parts"][0]["text"]
        else:
            body["systemInstruction"] = {"parts": [{"text": system}]}
    # Key travels in the x-goog-api-key header, never in the URL: URLs end up
    # in exception messages, logs and tracebacks (real leak 2026-07-15).
    r = _post_with_retry(spec["api"], f"{spec['url']}/models/{spec['api']}:generateContent",
                         headers={"Content-Type": "application/json", "x-goog-api-key": key}, json=body)
    d = r.json()
    try:
        text = d["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError):
        raise ProviderError(spec["api"], 200, "malformed response: missing candidates[0].content.parts[0].text")
    um = d.get("usageMetadata", {})
    return (text, d.get("modelVersion", spec["api"]), d.get("responseId"),
            um.get("promptTokenCount", 0), um.get("candidatesTokenCount", 0),
            um.get("cachedContentTokenCount", 0), None)


# agy print-mode timeout for the worker backend, overridable with
# AI_ROUTER_AGY_WORKER_TIMEOUT_S.
#
# Was 300 (the CLI's own --print-timeout default) on the theory that worker
# tasks are single-file edits. Measured 2026-09-04, T-948: seven consecutive
# dispatches of the same ~140-line module died at exactly 300s with zero
# output, while the identical task run straight through the CLI SUCCEEDED at
# **297.5s** — 48k of those tokens were thinking. The cap was not protecting
# us from a hung channel, it was cutting off work that was about to land, and
# a killed print-mode call returns nothing at all: the whole run is lost, not
# degraded. Reasoning models spend minutes before the first byte, so the
# budget has to be a multiple of the observed think time, not equal to it.
#
# Re-measured 2026-09-06: worker-run latency distribution off the ledger,
# p50=67.7s, p75=139s, p90=248.1s, p95=319s, p99=531.7s, max observed 1068.1s;
# only 4 of 495 worker runs (0.8%) ran longer than 600s historically, so 600s
# comfortably covers the p99 tail with margin while cutting the worst-case
# single-call budget by a third versus the old 900s. This is a maximum for
# ONE call_agy_print subprocess invocation, and a run with a self-fix retry
# can still take up to ~2x this in total wall time across two invocations —
# that is expected and unrelated to the token budget above.
AGY_WORKER_TIMEOUT_S = int(os.environ.get("AI_ROUTER_AGY_WORKER_TIMEOUT_S", "600"))

AGY_NO_TOOLS_ADDENDUM = (
    "\n\nIMPORTANT: you are running in headless TEXT-ONLY print mode for "
    "this task. You have no file-editing, shell, or tool-call access from "
    "here — any such attempt is a no-op. Respond with ONLY the sentinel "
    "blocks described above, as plain text. Do not attempt to write or "
    "edit any file yourself.\n"
)


_LAST_AGY_NUM_TURNS: int | None = None
_LAST_AGY_DURATION_S: float | None = None

def _classify_agy_timeout(timeout_s: float, model_name: str | None = None,
                          channel: str = "agy",
                          cache_path: Path | str | None = None) -> tuple[str, bool]:
    """Enrich an agy print-mode TIMEOUT message using T-1000's cached quota probe.

    Reads ONLY `<vault>/data/quota_probe.json` (or `cache_path` if injected for
    tests). Never writes the cache and never calls `agy` to probe.

    Returns (short_reason, quota_annotated):
    - Missing or unreadable cache file -> plain unenriched message, False (fail-open).
    - Fresh cached probe (within TTL) showing exhausted/unreachable -> quota message, True.
    - Existing readable cache with ok/stale/unmatched entry -> cause-unknown message, False.
    """
    plain = f"print mode exceeded {timeout_s}s"
    probe_cache_path = Path(cache_path) if cache_path is not None else (_vault_root() / "data" / "quota_probe.json")
    if not probe_cache_path.exists():
        return plain, False
    try:
        data = json.loads(probe_cache_path.read_text())
    except Exception:
        return plain, False
    if not isinstance(data, dict):
        return plain, False

    unknown_msg = (
        f"TIMEOUT (cause unknown — run --quota to check whether this was a quota hang): "
        f"print mode exceeded {timeout_s}s"
    )
    probed_at_str = data.get("probed_at")
    if not probed_at_str or not isinstance(probed_at_str, str):
        return unknown_msg, False
    try:
        ttl = load_delegation_policy().get("probe_cache_ttl_s", 300)
    except Exception:
        ttl = 300
    try:
        probed_at = datetime.fromisoformat(probed_at_str)
        if probed_at.tzinfo is None:
            probed_at = probed_at.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - probed_at).total_seconds()
    except Exception:
        return unknown_msg, False
    if age > ttl:
        return unknown_msg, False

    ladder = data.get("ladder") or []
    channel_rungs = [
        r for r in ladder
        if isinstance(r, dict) and r.get("channel") == channel
    ]
    matched_rungs = []
    if model_name:
        for r in channel_rungs:
            rm = r.get("model")
            if rm == model_name:
                matched_rungs.append(r)
                continue
            if rm and rm in MODELS and MODELS[rm].get("api") == model_name:
                matched_rungs.append(r)
                continue
            if rm:
                try:
                    if resolve_model(rm) == model_name:
                        matched_rungs.append(r)
                except Exception:
                    pass
    candidates = matched_rungs if matched_rungs else channel_rungs
    for r in candidates:
        state = str(r.get("status") or "").lower()
        if state in ("exhausted", "unreachable"):
            label = f"agy/{model_name}" if model_name else f"agy/{channel}"
            return (
                f"TIMEOUT (likely QUOTA — cached probe at {probed_at_str} showed "
                f"{label} {state}): print mode exceeded {timeout_s}s",
                True,
            )
    return unknown_msg, False


def call_agy_print(prompt: str, model_name: str, project_root: Path,
                    timeout_s: int = AGY_WORKER_TIMEOUT_S,
                    conversation_id: str | None = None,
                    max_tokens_per_run: int | None = None,
                    quota_cache_path: Path | str | None = None):
    """Invoke `agy` in headless print mode as a pure TEXT GENERATOR for the
    worker protocol (SPEC v1 / PATCH protocol). The router — not agy — is
    the only writer: parse_worker_response() + _write_files()/_apply_patches()
    parse this function's returned text and write to disk themselves.

    Belt-and-braces, TWO independent guards against agy touching the repo:
      1. --mode plan (agy --help confirms `plan` is a real, read-only mode
         alongside `accept-edits`) stops agy from attempting any edit at all.
      2. Deliberately NO --add-dir (verified 2026-07-21, see agent_delegate's
         comment on the same flag for the opposite case): even if plan mode
         were bypassed, without --add-dir agy (antigravity-cli) sandboxes any
         write into ~/.gemini/antigravity-cli/scratch/ instead of
         project_root, so it could never touch the real repo either way.
    The router's own parse_worker_response() + _write_files()/_apply_patches()
    stay the ONLY writer. Do not "fix" this by adding --add-dir or switching
    to --mode accept-edits — that would defeat the whole point of routing
    worker writes through the router instead of trusting the model's tool
    use. Contrast with agent_delegate(), the OPPOSITE case: there agy IS
    meant to be the writer, so it uses --add-dir + --mode accept-edits. Do
    not "harmonise" the two call sites.

    --output-format stream-json is now used instead of json specifically so a
    per-run token budget (AI_ROUTER_MAX_TOKENS_PER_RUN / --max-tokens-per-run,
    T-960) can kill a runaway conversation mid-flight instead of only detecting
    the overspend after the process has already exited — this was verified live
    against the CLI: streamed step_update events with state=="DONE" carry a
    per-turn usage.total_tokens that sums exactly to the final result event's
    total.

    Return shape matches what call_openai/call_gemini return, so
    _worker_delegate_inner can treat all three callers identically:
    (content, echoed_model, request_id, pin, pout, cache, cache_miss).
    Using --output-format stream-json DOES expose real
    input_tokens/output_tokens/cache_read_tokens, and the 3rd tuple slot now
    carries agy's conversation_id.
    """
    global _LAST_AGY_NUM_TURNS, _LAST_AGY_DURATION_S
    _LAST_AGY_NUM_TURNS = None
    _LAST_AGY_DURATION_S = None

    agy_bin = _require_cli_bin("agy")
    cmd = [agy_bin, "-p", prompt, "--model", model_name, "--mode", "plan",
           "--dangerously-skip-permissions", "--output-format", "stream-json",
           "--print-timeout", f"{timeout_s}s"]
    # No --effort, deliberately. The effort level is already baked into the
    # model id (`-high`/`-medium`/`-low`), and agy hard-errors when the flag is
    # sent alongside the Claude ids: `--effort is not supported for model
    # "claude-sonnet-4-6"`. Verified against the live CLI 2026-07-29 — passing
    # the full id with no --effort is the one rule that works for all 11 models.
    if conversation_id is not None:
        cmd.extend(["--conversation", conversation_id])

    budget = _resolve_max_tokens_per_run(max_tokens_per_run)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(project_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "AI_ROUTER_IN_WORKER": "1"},
        )
    except FileNotFoundError:
        # _require_cli_bin resolved a path above, so reaching here means it was
        # unlinked between the check and the exec — report it the same way.
        raise ProviderError("agy", "NOT_FOUND",
            f"agy binary vanished at {agy_bin} between resolution and exec. "
            "Set AI_ROUTER_AGY_BIN to the agy binary's absolute path.") from None

    done_event = threading.Event()
    watchdog_state = {"timeout": False}

    def _watchdog():
        if not done_event.wait(timeout_s):
            if proc.poll() is None:
                watchdog_state["timeout"] = True
                proc.kill()

    watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
    watchdog_thread.start()

    running_total = 0
    result_event = None
    killed_for_budget = False
    raw_tail = []

    try:
        if proc.stdout:
            for line in proc.stdout:
                raw_tail.append(line)
                if len(raw_tail) > 20:
                    raw_tail.pop(0)
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    evt = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if evt.get("event") == "step_update":
                    su = evt.get("step_update") or {}
                    if su.get("step_type") == "agent_response" and su.get("state") == "DONE":
                        usage = su.get("usage") or {}
                        running_total += usage.get("total_tokens", 0)
                        if budget > 0 and running_total > budget:
                            killed_for_budget = True
                            proc.kill()
                            break
                elif evt.get("event") == "result":
                    result_event = evt.get("result")
                    break
    finally:
        done_event.set()

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)

    stderr_out = proc.stderr.read() if proc.stderr else ""

    if killed_for_budget:
        raise ProviderError(
            "agy", "BUDGET_EXCEEDED",
            f"worker run killed after reaching {running_total} tokens, "
            f"over the per-run budget of {budget} "
            f"(AI_ROUTER_MAX_TOKENS_PER_RUN env var, or --max-tokens-per-run, to raise it for one call)"
        )
    elif watchdog_state["timeout"]:
        reason, quota_annotated = _classify_agy_timeout(
            timeout_s, model_name=model_name, channel="agy", cache_path=quota_cache_path
        )
        raise ProviderError("agy", "TIMEOUT", reason, quota_annotated=quota_annotated)
    elif proc.returncode != 0:
        reason = (stderr_out or "".join(raw_tail) or "").strip()[:500]
        raise ProviderError("agy", proc.returncode, reason)
    elif result_event is None:
        raise ProviderError(
            "agy", "EMPTY" if not raw_tail else "BAD_JSON",
            ("".join(raw_tail))[:300] or "empty stdout from agy print mode"
        )
    elif result_event.get("status") != "SUCCESS":
        raise ProviderError("agy", "BAD_JSON", json.dumps(result_event)[:300])

    content = (result_event.get("response") or "").strip()
    usage = result_event.get("usage") or {}
    pin = usage.get("input_tokens", 0)
    pout = usage.get("output_tokens", 0)
    cache = usage.get("cache_read_tokens", 0)
    conv_id = result_event.get("conversation_id")
    _LAST_AGY_NUM_TURNS = result_event.get("num_turns")
    _LAST_AGY_DURATION_S = result_event.get("duration_seconds")

    return (content, model_name, conv_id, pin, pout, cache, None)


def call_xai_responses(spec: dict, key: str, history: list, system: str,
                        max_output_tokens: int = 8192, web_search: bool = True,
                        max_tool_calls: int = XAI_MAX_TOOL_CALLS):
    """POST {url}/responses — xAI's Agent Tools API. The old chat/completions
    live-search request field is 410 Gone ("Live search is deprecated.
    Please switch to the Agent Tools API") as of 2026-07; this is the
    replacement, live-verified by the architect on 2026-07-27
    (WO-ai-router-0024).

    `max_tool_calls` caps server-side web_search calls per request — see
    XAI_MAX_TOOL_CALLS above for why this is mandatory, not cosmetic.

    Response shape has NO `output_text` convenience field. Text lives at
    output[] -> item.type=="message" -> item.content[] ->
    c.type=="output_text" -> c.text (citations ride in c.annotations[] as
    url_citation). output[] also carries `reasoning` and `web_search_call`
    items, which are skipped. usage.cost_in_usd_ticks (1 tick = 1e-10 USD)
    is xAI's own billed cost and is stashed via the module-level
    _LAST_TRUE_COST for the caller to use verbatim instead of the
    token-table estimate (the table cannot see per-search-call billing).
    """
    msgs = ([{"role": "system", "content": system}] if system else []) + history
    body = {"model": spec["api"], "input": msgs, "max_output_tokens": max_output_tokens}
    if web_search:
        body["tools"] = [{"type": t} for t in _XAI_ALLOWED_SEARCH_TOOLS]
        body["max_tool_calls"] = max_tool_calls

    r = _post_with_retry(spec["api"], f"{spec['url']}/responses",
                         headers={"Authorization": f"Bearer {key}"}, json=body)
    d = r.json()

    if d.get("status") != "completed":
        raise ProviderError(spec["api"], 200,
            f"incomplete response: status={d.get('status')!r} "
            f"incomplete_details={d.get('incomplete_details')!r}")

    text = None
    for item in d.get("output") or []:
        if item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if c.get("type") == "output_text":
                text = c.get("text")
                break
        if text is not None:
            break
    if text is None:
        raise ProviderError(spec["api"], 200, "malformed response: no output_text in output[]")

    u = d.get("usage", {})
    cached = (u.get("input_tokens_details") or {}).get("cached_tokens", 0)
    tool_usage = u.get("server_side_tool_usage_details") or {}
    web_search_calls = tool_usage.get("web_search_calls", 0)
    if web_search and web_search_calls >= max_tool_calls:
        logger.warning(f"⚠️  xai web_search hit max_tool_calls={max_tool_calls} "
                        f"— answer may be truncated research")

    x_search_calls = tool_usage.get("x_search_calls", 0)
    if x_search_calls > 0:
        logger.warning(f"⚠️  xai x_search unexpectedly billed/enabled server-side: {x_search_calls} calls (never requested)")

    global _LAST_TRUE_COST
    ticks = u.get("cost_in_usd_ticks")
    _LAST_TRUE_COST = {"cost_usd": ticks / 1e10, "web_search_calls": web_search_calls} if ticks is not None else None

    return (text, d.get("model"), d.get("id"),
            u.get("input_tokens", 0), u.get("output_tokens", 0),
            cached, None)


# Sentinel-line protocol (not markdown fences: file content may itself contain
# backticks). Full-file replacement only — cheap models are unreliable with diffs.
# Rationale: Markdown code fences fail when the target file contains fences itself.
# Known limit: A literal `===END FILE===` line inside the target code would truncate
# the parse. This is accepted because worker files are code, so a sentinel collision
# is purely theoretical and extremely unlikely in practice.
WORKER_PROTOCOL_SYSTEM = """You are a coding worker. You are given a task and the \
current content of one or more files. Make the requested change and respond using \
EXACTLY this format — no markdown code fences, no commentary outside these markers:

===FILE: relative/path/from/project/root.py===
<entire new file content — full replacement, never a diff or patch>
===END FILE===
(repeat the FILE block for every file you changed)

For a file marked "large" below, you MUST NOT use a FILE block — use one or
more PATCH blocks instead, one per distinct edit:

===PATCH: relative/path/from/project/root.py===
===OLD===
<literal text that currently exists in the file, verbatim, including
indentation — copied EXACTLY from the CURRENT FILE content you were given>
===NEW===
<replacement text>
===END PATCH===
(repeat the PATCH block for every distinct edit; OLD must match EXACTLY ONE
location in the file — if the text you want to change appears more than
once, include enough surrounding context in OLD to make it unique)

===SUMMARY===
3-5 lines: what was done, what was NOT done, any assumption you made.
===END SUMMARY===

Rules:
- Always emit the FULL file content for a FILE block, never a partial diff.
- Only emit FILE/PATCH blocks for files you are actually changing.
- Never wrap file content in markdown fences.
- Paths are relative to the project root: no leading slash, no ".." segments.
- OLD text in a PATCH block must be copied verbatim from the file content
  you were given — never paraphrased, re-indented, or reconstructed from
  memory. If you cannot quote it exactly, use a smaller/different OLD span
  that you CAN quote exactly.
"""

_FILE_START_RE = re.compile(r"^===FILE: (.+)===$")
_FILE_END = "===END FILE==="
_PATCH_START_RE = re.compile(r"^===PATCH: (.+)===$")
_OLD_START = "===OLD==="
_NEW_START = "===NEW==="
_PATCH_END = "===END PATCH==="
_SUMMARY_START = "===SUMMARY==="
_SUMMARY_END = "===END SUMMARY==="

CONTEXT_DISCIPLINE_PREAMBLE = """=== CONTEXT DISCIPLINE ===
- Read a file ONCE, whole; never re-read an unchanged file (scroll, don't re-fetch).
- Prefer `grep -n` to locate, then read ONLY the needed section.
- Batch related reads into one command, not N small ones.
- One WO phase per session; end session between phases.
- Never paste large file bodies into your own replies/summaries.
- At task end, report tokens/cost if the harness exposes them.
==========================
"""


def parse_worker_response(text: str):
    """Parse sentinel-line blocks. Returns (files: list[(path, content)],
    patches: list[(path, old, new)], summary: str|None).

    Regex on line starts per SPEC v1 — content between markers is written verbatim
    (a trailing newline is added by the caller if missing, never here).

    PATCH blocks (the large-file guard) are the
    mandatory alternative to a full ===FILE=== rewrite for files at/above
    LARGE_FILE_BYTES: ===PATCH: path=== / ===OLD=== / ===NEW=== /
    ===END PATCH===. `old`/`new` are joined verbatim from their line ranges,
    exactly like a FILE body — no stripping, no normalisation. A malformed
    PATCH header (missing the ===OLD=== sentinel right after it) is simply
    not treated as a patch; parsing falls through to the next line so a
    single bad block can never hang the parser.
    """
    lines = text.split("\n")
    files, patches, summary = [], [], None
    i, n = 0, len(lines)
    while i < n:
        line = lines[i].rstrip("\r")
        m = _FILE_START_RE.match(line)
        if m:
            path = m.group(1).strip()
            i += 1
            body = []
            while i < n and lines[i].rstrip("\r") != _FILE_END:
                body.append(lines[i])
                i += 1
            files.append((path, "\n".join(body)))
            i += 1  # skip ===END FILE===
            continue
        m2 = _PATCH_START_RE.match(line)
        if m2:
            path = m2.group(1).strip()
            i += 1
            if i >= n or lines[i].rstrip("\r") != _OLD_START:
                # Malformed: no ===OLD=== right after the header. Do not
                # consume further lines as part of this non-patch — let the
                # outer loop reprocess line i normally (no infinite loop:
                # i already advanced past the ===PATCH:...=== header line).
                continue
            i += 1  # skip ===OLD===
            old_body = []
            while i < n and lines[i].rstrip("\r") != _NEW_START:
                old_body.append(lines[i])
                i += 1
            i += 1  # skip ===NEW===
            new_body = []
            while i < n and lines[i].rstrip("\r") != _PATCH_END:
                new_body.append(lines[i])
                i += 1
            patches.append((path, "\n".join(old_body), "\n".join(new_body)))
            i += 1  # skip ===END PATCH===
            continue
        if line == _SUMMARY_START:
            i += 1
            body = []
            while i < n and lines[i].rstrip("\r") != _SUMMARY_END:
                body.append(lines[i])
                i += 1
            summary = "\n".join(body).strip()
            i += 1
            continue
        i += 1
    return files, patches, summary


def _normalize_allow_pattern(pat: str, root: Path) -> str:
    """Normalize an --allow-write glob pattern against the resolved workdir."""
    p_norm = pat.strip().replace("\\", "/")
    if not p_norm:
        return ""
    p_obj = Path(p_norm)
    if p_obj.is_absolute():
        return p_obj.resolve().as_posix()
    return (root / p_norm).resolve().as_posix()


def _classify_rejection(reason: str) -> str:
    """Classify a rejection reason for structured ledger logging."""
    r = reason.lower()
    outside = "outside workdir" in r
    not_allowed = "allow-write" in r
    if outside and not_allowed:
        return "both"
    if outside:
        return "outside_workdir"
    if not_allowed:
        return "not_in_allow_write"
    return "other"


def _safe_write_path(rel: str, project_root: Path, allow_patterns: list):
    """Path safety per SPEC v1 (T-1010). Returns (resolved_path, None) or (None, reason).

    Both the worker-reported path and every --allow-write pattern are
    normalized against the resolved dispatch workdir before comparison so
    absolute and relative spellings of the same location behave identically.
    Symlinks are resolved before checking containment.
    """
    if not rel:
        return None, "empty path"
    norm = rel.replace("\\", "/")
    root = project_root.resolve()
    is_win_abs = len(norm) > 1 and norm[1] == ":"
    raw_path = Path(norm)
    if is_win_abs:
        candidate = raw_path
        in_workdir = False
        mechanism = "absolute path"
    elif raw_path.is_absolute():
        candidate = raw_path.resolve()
        in_workdir = candidate == root or root in candidate.parents
        mechanism = "absolute path"
    else:
        candidate = (root / norm).resolve()
        in_workdir = candidate == root or root in candidate.parents
        mechanism = ".. traversal" if ".." in norm.split("/") else "symlink"

    norm_patterns = [np for p in allow_patterns if (np := _normalize_allow_pattern(p, root))]
    if not norm_patterns:
        allow_ok = False
        allow_err = "no --allow-write patterns given"
    else:
        cand_posix = candidate.as_posix()
        allow_ok = any(fnmatch.fnmatch(cand_posix, pat) for pat in norm_patterns)
        allow_err = "not covered by --allow-write" if not allow_ok else None

    if not in_workdir:
        if not allow_ok:
            return None, f"outside workdir ({mechanism}) and {allow_err}: resolved={candidate} workdir={root}"
        return None, f"outside workdir ({mechanism}): resolved={candidate} workdir={root}"
    if not allow_ok:
        return None, allow_err
    return candidate, None


# Owner decree 2026-07-27 (root cause of the 50KB->245-line incident): a
# cheap worker model must never full-rewrite a file this large — it must
# emit ===PATCH: blocks instead. MAX_SHRINK_RATIO catches the same failure
# mode on smaller files (a "fix" that quietly drops most of the file).
LARGE_FILE_BYTES = 12_000
MAX_SHRINK_RATIO = 0.5

# Filesystem-level --allow-write enforcement (NOTE-2026-09-13).
# Some agentic runners (e.g. agy) can mutate files directly on disk despite
# tool-restriction prompts, bypassing _safe_write_path() on parsed ===FILE===
# blocks. We snapshot non-allowed files before invoking the runner, detect
# any created/modified/deleted file outside --allow-write after the runner
# returns (even on error), restore exact pre-run bytes (or unlink created
# files), and fail verification loudly as WROTE_OUTSIDE_ALLOW_LIST.
_FS_SNAPSHOT_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".ruff_cache", ".mypy_cache",
})
_FS_SNAPSHOT_MAX_CONTENT_BYTES = 10 * 1024 * 1024


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _is_path_allowed_posix(cand_posix: str, norm_patterns: list[str]) -> bool:
    if not norm_patterns:
        return False
    return any(fnmatch.fnmatch(cand_posix, pat) for pat in norm_patterns)


def _should_skip_snapshot_dir(rel_dir_parts: tuple[str, ...], dirname: str) -> bool:
    if dirname in _FS_SNAPSHOT_SKIP_DIRS:
        return True
    if rel_dir_parts == (".claude",) and dirname == "worktrees":
        return True
    return False


def _router_state_paths() -> tuple[set[Path], set[Path]]:
    """Return (ignored_files, ignored_dirs) for ai-router's own runtime state.

    In production these live in the vault outside the project repo, but in
    isolated tests they may be pointed inside project_root (tmp_path).
    Excluding them prevents the fs-enforcement guard from reverting the
    router's own audit/session/cache writes.
    """
    files = {p.resolve() for p in (AUDIT, CACHE, WORKER_SESSIONS) if isinstance(p, Path)}
    dirs = {SESSIONS.resolve()} if isinstance(SESSIONS, Path) else set()
    return files, dirs


def _snapshot_non_allowed_files(
    project_root: Path, allow_patterns: list[str]
) -> tuple[dict[str, tuple[str, bytes | None]], set[str]]:
    """Capture {rel_posix: (sha256, bytes_or_None)} for non-allowed files under project_root.

    Files larger than _FS_SNAPSHOT_MAX_CONTENT_BYTES still have their SHA-256
    recorded so any change is detected; bytes are None and restore falls back
    to `git checkout -- <rel>`.
    """
    root = project_root.resolve()
    if not root.exists():
        return {}, set()
    norm_patterns = [np for p in allow_patterns if (np := _normalize_allow_pattern(p, root))]
    ignored_files, ignored_dirs = _router_state_paths()
    snapshot: dict[str, tuple[str, bytes | None]] = {}
    pre_dirs: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dp = Path(dirpath)
        try:
            rel_dir = dp.relative_to(root)
        except ValueError:
            dirnames[:] = []
            continue
        rel_parts = () if rel_dir == Path(".") else rel_dir.parts
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not _should_skip_snapshot_dir(rel_parts, d)
            and (dp / d).resolve() not in ignored_dirs
        ]
        for d in dirnames:
            pre_dirs.add((rel_dir / d).as_posix() if rel_parts else d)

        for fname in sorted(filenames):
            fpath = dp / fname
            if fpath.is_symlink():
                continue
            try:
                if not fpath.is_file():
                    continue
                cand = fpath.resolve()
                if cand in ignored_files:
                    continue
                if not (cand == root or root in cand.parents):
                    continue
                if _is_path_allowed_posix(cand.as_posix(), norm_patterns):
                    continue
                rel = fpath.relative_to(root).as_posix()
                st = fpath.stat()
                if st.st_size <= _FS_SNAPSHOT_MAX_CONTENT_BYTES:
                    raw = fpath.read_bytes()
                    digest = hashlib.sha256(raw).hexdigest()
                    snapshot[rel] = (digest, raw)
                else:
                    digest = _file_sha256(fpath)
                    snapshot[rel] = (digest, None)
            except OSError:
                continue

    return snapshot, pre_dirs


def _git_restore_file(root: Path, rel: str) -> bool:
    try:
        r = subprocess.run(
            ["git", "-C", str(root), "checkout", "--", rel],
            capture_output=True, text=True, timeout=15, check=False,
        )
        return r.returncode == 0
    except Exception:
        return False


def _restore_non_allowed_changes(
    project_root: Path,
    allow_patterns: list[str],
    snapshot: dict[str, tuple[str, bytes | None]],
    pre_dirs: set[str],
) -> list[dict]:
    """Compare current non-allowed files against snapshot, restore violations, and verify.

    Returns a sorted list of violation dicts:
      {"path": rel_posix, "kind": "created"|"modified"|"deleted", "restored": bool}
    """
    root = project_root.resolve()
    if not root.exists():
        return []
    norm_patterns = [np for p in allow_patterns if (np := _normalize_allow_pattern(p, root))]
    ignored_files, ignored_dirs = _router_state_paths()

    current: dict[str, str] = {}
    new_dirs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dp = Path(dirpath)
        try:
            rel_dir = dp.relative_to(root)
        except ValueError:
            dirnames[:] = []
            continue
        rel_parts = () if rel_dir == Path(".") else rel_dir.parts
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not _should_skip_snapshot_dir(rel_parts, d)
            and (dp / d).resolve() not in ignored_dirs
        ]
        for d in dirnames:
            d_rel = (rel_dir / d).as_posix() if rel_parts else d
            if d_rel not in pre_dirs:
                new_dirs.append(dp / d)

        for fname in sorted(filenames):
            fpath = dp / fname
            if fpath.is_symlink():
                continue
            try:
                if not fpath.is_file():
                    continue
                cand = fpath.resolve()
                if cand in ignored_files:
                    continue
                if not (cand == root or root in cand.parents):
                    continue
                if _is_path_allowed_posix(cand.as_posix(), norm_patterns):
                    continue
                rel = fpath.relative_to(root).as_posix()
                current[rel] = _file_sha256(fpath)
            except OSError:
                continue

    violations: list[dict] = []

    # Created non-allowed files: unlink and confirm gone.
    for rel in sorted(set(current) - set(snapshot)):
        target = root / rel
        restored = False
        try:
            target.unlink(missing_ok=True)
            restored = not target.exists()
        except OSError:
            restored = False
        violations.append({"path": rel, "kind": "created", "restored": restored})

    # Deleted non-allowed files: restore bytes (or git checkout fallback) and verify hash.
    for rel in sorted(set(snapshot) - set(current)):
        pre_sha, raw = snapshot[rel]
        target = root / rel
        restored = False
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if raw is not None:
                target.write_bytes(raw)
            else:
                _git_restore_file(root, rel)
            restored = target.exists() and _file_sha256(target) == pre_sha
        except OSError:
            restored = False
        violations.append({"path": rel, "kind": "deleted", "restored": restored})

    # Modified non-allowed files: restore bytes (or git checkout fallback) and verify hash.
    for rel in sorted(set(snapshot) & set(current)):
        pre_sha, raw = snapshot[rel]
        if current[rel] == pre_sha:
            continue
        target = root / rel
        restored = False
        try:
            if raw is not None:
                target.write_bytes(raw)
            else:
                _git_restore_file(root, rel)
            restored = target.exists() and _file_sha256(target) == pre_sha
        except OSError:
            restored = False
        violations.append({"path": rel, "kind": "modified", "restored": restored})

    # Remove newly created empty directories deepest-first when cleaning up created files.
    if any(v["kind"] == "created" for v in violations):
        for dpath in sorted(new_dirs, key=lambda p: len(p.parts), reverse=True):
            try:
                if dpath.exists() and not any(dpath.iterdir()):
                    dpath.rmdir()
            except OSError:
                continue

    violations.sort(key=lambda v: v["path"])
    return violations


def _human_size(n: int) -> str:
    return f"{n}b" if n < 1024 else f"{n / 1024:.1f}k"


def _apply_patches(patches: list, project_root: Path, allow_patterns: list):
    """Apply ===PATCH: blocks. ASSERT-style exact match ONLY: `old` must
    appear in the current file content EXACTLY ONCE, byte for byte. No
    regex, no whitespace normalisation, no "closest match" fallback — a
    fuzzy match here would silently corrupt the file, which is exactly the
    failure mode this protocol exists to prevent.
    """
    applied, rejected = [], []
    for rel, old, new in patches:
        path, err = _safe_write_path(rel, project_root, allow_patterns)
        if err:
            rejected.append((rel, err))
            continue
        if not path.exists():
            rejected.append((rel, "PATCH target does not exist — use ===FILE: for a new file"))
            continue
        content = path.read_text()
        count = content.count(old)
        if count == 0:
            rejected.append((rel, "OLD text not found verbatim"))
            continue
        if count > 1:
            rejected.append((rel, f"OLD text ambiguous ({count} matches)"))
            continue
        new_content = content.replace(old, new, 1)
        path.write_text(new_content)
        new_size = len(new_content.encode())
        # (path, resulting size, delta) — size stays an int so this list can be
        # formatted and audited with the same helpers as _write_files() output.
        applied.append((rel, new_size, new_size - len(content.encode())))
    return applied, rejected


def _write_files(files: list, project_root: Path, allow_patterns: list, allow_full_rewrite: bool = False):
    """Write ===FILE: blocks. Guards a full rewrite of an existing file per
    the large-file protocol:
      - existing size >= LARGE_FILE_BYTES: reject, the model must use
        ===PATCH: instead.
      - new size < MAX_SHRINK_RATIO * existing size: reject as a suspicious
        shrink (the actual 50KB->245-line incident pattern).
    Both guards are bypassed ONLY by allow_full_rewrite=True (CLI
    --allow-full-rewrite; deliberately NOT exposed on the MCP tool).
    """
    written, rejected = [], []
    for rel, content in files:
        path, err = _safe_write_path(rel, project_root, allow_patterns)
        if err:
            rejected.append((rel, err))
            continue
        data = content if content.endswith("\n") else content + "\n"
        new_size = len(data.encode())
        if path.exists() and not allow_full_rewrite:
            existing_size = path.stat().st_size
            if existing_size >= LARGE_FILE_BYTES:
                rejected.append((rel, f"large file ({_human_size(existing_size)}): full rewrite "
                                       f"forbidden — use ===PATCH:"))
                continue
            if existing_size > 0 and new_size < MAX_SHRINK_RATIO * existing_size:
                rejected.append((rel, f"suspicious shrink {_human_size(existing_size)} -> "
                                       f"{_human_size(new_size)} — use ===PATCH: or --allow-full-rewrite"))
                continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        written.append((rel, new_size))
    return written, rejected


def _tail_lines(text: str, n: int) -> str:
    return "\n".join(text.splitlines()[-n:])


def run_verify(cmd: str, cwd: Path):
    """Run --verify. Output is captured, NEVER printed in full. Returns (ok, output, elapsed_s, returncode)."""
    t0 = time.time()
    try:
        # shell=True is deliberate and required to support shell pipelines (e.g., cmd1 | cmd2)
        # in verify commands. The caller is trusted by design, so shlex/shell=False is rejected.
        r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True,  # noqa: PLW1510
                           text=True, timeout=VERIFY_TIMEOUT)
        ok = r.returncode == 0
        output = (r.stdout or "") + (r.stderr or "")
        returncode = r.returncode
    except subprocess.TimeoutExpired:
        ok, output = False, f"TIMEOUT after {VERIFY_TIMEOUT}s"
        returncode = None
    return ok, output, time.time() - t0, returncode


def _targets_look_like_code(files_arg: str, allow_write_arg: str,
                            is_research: bool = False) -> bool:
    """True when a declared write target (from EITHER --files or
    --allow-write — allow_write_arg is the actual write-permission boundary,
    so a broad glob there counts just as much as a literal path in --files)
    carries one of CODE_EXTENSIONS, OR when there is no declared target at
    all (delegate_agent's open-ended workdir has no --files/--allow-write —
    the safe default there is "assume code", since agent mode exists
    specifically for multi-step coding tasks over unknown files).

    Research-mode calls (`is_research=True`) are read-only by construction
    and never write code, so they bypass the "no declared target => assume
    code" heuristic (T-1002).

    A glob with no literal extension (e.g. "docs/**", "src/**") proves
    nothing either way per the DoD's literal "matches a code extension"
    wording, so it is not itself treated as code — but it also does not
    clear a run that has a genuine code-extension candidate alongside it.
    """
    if is_research:
        return False
    candidates = [f.strip() for f in (files_arg or "").split(",") if f.strip()]
    candidates += [p.strip() for p in (allow_write_arg or "").split(",") if p.strip()]
    if not candidates:
        return True
    return any(Path(c).suffix in CODE_EXTENSIONS for c in candidates)


def _resolve_max_files_per_run(max_files: int | None) -> int:
    if max_files is not None:
        return max_files
    try:
        return int(os.environ.get("AI_ROUTER_MAX_FILES_PER_RUN", DEFAULT_MAX_FILES_PER_RUN))
    except ValueError:
        return DEFAULT_MAX_FILES_PER_RUN


def _resolve_max_input_bytes_per_run(max_input_bytes: int | None) -> int:
    if max_input_bytes is not None:
        return max_input_bytes
    try:
        return int(os.environ.get("AI_ROUTER_MAX_INPUT_BYTES_PER_RUN",
                                  DEFAULT_MAX_INPUT_BYTES_PER_RUN))
    except ValueError:
        return DEFAULT_MAX_INPUT_BYTES_PER_RUN


# T-960: per-run token circuit breaker default. Justified against the
# ledger's own worker-run token distribution (2026-09-06 analysis): the
# 2026-09-05/06 runaway rows that burned the weekly quota ran 9.4M-53M
# tokens; historically PASSING (successful) worker runs reached this range
# too but only 5 of 276 (~1.8%, ~p98) exceeded 8,000,000 — this budget
# stops a run in the runaway zone while leaving ~98% of legitimate work
# untouched. Override per call with --max-tokens-per-run or the env var.
DEFAULT_MAX_TOKENS_PER_RUN = 8_000_000

# T-960: coded safety-net default for the daily per-channel TOKEN budget,
# applied to every agy subscription channel (quota_channel starting with
# "google-ai-pro") that budgets.json does not explicitly override via
# "daily_token_budget". Justified against the ledger: the worst NORMAL day
# (excluding the two 2026-09-05/06 quota-loss days) topped out at 12,893,374
# tokens on google-ai-pro-gemini; the two crisis days hit 147,514,702 and
# 106,191,856. 20,000,000 sits ~55% above the worst normal day while still
# catching a repeat of the crisis pattern at ~14% of the damage it did
# before this breaker existed. This is a CODED fallback so the daily
# breaker is on by default even if nobody edits budgets.json — silent
# overspend is forbidden even by omission.
DEFAULT_DAILY_TOKEN_BUDGET = 20_000_000

# Conservative fallback when os.sysconf("SC_ARG_MAX") is unavailable (e.g.
# platforms without POSIX SC_ARG_MAX). 262,144 bytes (256 KiB).
DEFAULT_ARGV_CAPACITY_BYTES = 262_144
# Safety headroom reserved for environment variables, CLI flags, and wrapper
# framing when validating an overridden max_input_bytes against OS argv capacity.
ARGV_SAFETY_HEADROOM_BYTES = 32_768


def _get_argv_capacity_bytes() -> int:
    try:
        return int(os.sysconf("SC_ARG_MAX"))
    except (AttributeError, ValueError, OSError):
        return DEFAULT_ARGV_CAPACITY_BYTES


def _env_bytes() -> int:
    return sum(
        len(k.encode("utf-8", errors="replace")) + len(v.encode("utf-8", errors="replace")) + 2
        for k, v in os.environ.items()
    )


def _estimate_system_prompt_overhead_bytes() -> int:
    try:
        return (
            len(WORKER_PROTOCOL_SYSTEM.encode("utf-8", errors="replace"))
            + len(AGY_NO_TOOLS_ADDENDUM.encode("utf-8", errors="replace"))
            + 1_024
        )
    except Exception:
        return 16_384


def _resolve_max_tokens_per_run(max_tokens_per_run: int | None) -> int:
    if max_tokens_per_run is not None:
        return max_tokens_per_run
    try:
        return int(os.environ.get("AI_ROUTER_MAX_TOKENS_PER_RUN", DEFAULT_MAX_TOKENS_PER_RUN))
    except ValueError:
        return DEFAULT_MAX_TOKENS_PER_RUN


def _enforce_verify_and_cap(files_arg: str, allow_write_arg: str, verify_cmd: str,
                             no_verify_reason: str | None, max_files: int | None,
                             project_root: Path | None = None,
                             max_input_bytes: int | None = None,
                             is_research: bool = False,
                             model: str | None = None,
                             via: str | None = None,
                             task_text: str = "",
                             max_tokens_per_run: int | None = None,
                             unlimited_tokens_reason: str | None = None) -> None:
    """T-954 mechanical pre-call gate. MUST be the first thing a delegation
    entry point does — before check_budget, before resolve_model, before any
    provider call. Raises ValueError (never sys.exit — callers already catch
    ValueError and turn it into a clean CLI/MCP error) so the cost of a
    rejected run is exactly zero tokens.
    """
    _gate_t0 = time.time()

    def _log_rejected(reason: str) -> None:
        try:
            proj, cmt = project_info()
        except Exception:
            proj, cmt = ("unknown", "unknown")
        try:
            resolved_m = resolve_model(model) if model else "unknown"
        except Exception:
            resolved_m = model or "unknown"
        root_str = str(Path(project_root).resolve()) if project_root else str(Path.cwd().resolve())
        try:
            _write_worker_audit(
                resolved_m, resolved_m, proj, cmt, [], [],
                verify_cmd, "REJECTED", 0, 0.0, via=via,
                cost_unknown=False, latency_s=time.time() - _gate_t0,
                no_verify_reason=no_verify_reason, workdir=root_str,
                error_reason=reason,
            )
        except Exception as log_err:
            logger.warning(f"Could not write REJECTED ledger row: {log_err}")

    if no_verify_reason is not None and not no_verify_reason.strip():
        raise ValueError(
            "--no-verify-reason was given but is empty/whitespace — give a "
            "real reason or drop the flag entirely."
        )

    if unlimited_tokens_reason is not None and not unlimited_tokens_reason.strip():
        raise ValueError(
            "--unlimited-tokens-reason was given but is empty/whitespace — give a "
            "real reason or drop the flag entirely."
        )

    effective_token_budget = _resolve_max_tokens_per_run(max_tokens_per_run)
    if effective_token_budget <= 0 and (
        unlimited_tokens_reason is None or not unlimited_tokens_reason.strip()
    ):
        raise ValueError(
            "max_tokens_per_run=0 disables the per-run token circuit breaker and "
            "requires a non-empty written reason via --unlimited-tokens-reason / "
            "unlimited_tokens_reason (T-1005: silent overspend is forbidden even by omission)."
        )

    if not verify_cmd and (no_verify_reason is None or not no_verify_reason.strip()):
        if _targets_look_like_code(files_arg, allow_write_arg, is_research=is_research):
            raise ValueError(
                "this delegation would write code with no --verify given (T-954: "
                "an unverified code run is a delegation whose only quality signal "
                "is the worker's own claim). Pass --verify \"<test command>\" "
                "(e.g. 'uv run pytest -q'), or if this really is a docs/text-only "
                "run, pass --no-verify-reason \"<why verify is unnecessary>\"."
            )

    rel_files = [f.strip() for f in (files_arg or "").split(",") if f.strip()]
    cap = _resolve_max_files_per_run(max_files)
    if len(rel_files) > cap:
        msg = (
            f"{len(rel_files)} files requested in one delegation, over the cap of "
            f"{cap} (AI_ROUTER_MAX_FILES_PER_RUN env var, or --max-files to "
            f"override this one call). Split the work into smaller, "
            f"independently-verifiable dispatches — a flash-class model loses "
            f"the thread across large fan-outs (rule 070 evidence: Arix Sense "
            f"0005, 13 blocking defects)."
        )
        _log_rejected(msg)
        raise ValueError(msg)

    # Input-size cap (T-959) + OS argv capacity guard on override (T-1004).
    # Files are read from disk by the worker, so their on-disk size is what
    # actually reaches the provider. stat() only — never read the files here,
    # or the gate costs what it is trying to save.
    byte_cap = _resolve_max_input_bytes_per_run(max_input_bytes)
    is_override_above_default = (byte_cap == 0) or (byte_cap > DEFAULT_MAX_INPUT_BYTES_PER_RUN)
    if rel_files and (byte_cap > 0 or is_override_above_default):
        root = Path(project_root) if project_root else Path.cwd()
        sized = []
        for rel in rel_files:
            fp = Path(rel)
            if not fp.is_absolute():
                fp = root / rel
            try:
                sized.append((rel, fp.stat().st_size))
            except OSError:
                # A path that does not exist yet is a file the worker will
                # create. It contributes nothing to the input.
                continue
        total = sum(n for _, n in sized)
        if byte_cap > 0 and total > byte_cap:
            worst = ", ".join(f"{r} ({n // 1024} KB)"
                              for r, n in sorted(sized, key=lambda x: -x[1])[:3])
            msg = (
                f"this delegation would send {total // 1024} KB of files to the "
                f"worker, over the cap of {byte_cap // 1024} KB "
                f"(AI_ROUTER_MAX_INPUT_BYTES_PER_RUN env var, or --max-input-bytes "
                f"to override this one call). Largest: {worst}. Split the work, or "
                f"quote the few relevant lines in the prompt instead of passing the "
                f"whole file — T-959: input size, not retry count, is what burned "
                f"93% of two days of agy quota on 2026-09-06."
            )
            _log_rejected(msg)
            raise ValueError(msg)
        if is_override_above_default:
            task_bytes = len((task_text or "").encode("utf-8", errors="replace"))
            overhead_bytes = _estimate_system_prompt_overhead_bytes()
            env_bytes = _env_bytes()
            arg_max = _get_argv_capacity_bytes()
            usable_cap = max(0, arg_max - env_bytes - ARGV_SAFETY_HEADROOM_BYTES)
            estimated_total = total + task_bytes + overhead_bytes
            if estimated_total > usable_cap:
                worst = ", ".join(f"{r} ({n // 1024} KB)"
                                  for r, n in sorted(sized, key=lambda x: -x[1])[:3])
                msg = (
                    f"this delegation's overridden --max-input-bytes would send an "
                    f"estimated {estimated_total // 1024} KB ({estimated_total:,} bytes) "
                    f"to the worker argv (files: {total // 1024} KB, task+system overhead: "
                    f"{(task_bytes + overhead_bytes) // 1024} KB), exceeding the OS argv "
                    f"capacity of {usable_cap // 1024} KB ({usable_cap:,} bytes usable of "
                    f"{arg_max:,} SC_ARG_MAX after env/headroom). Largest: {worst}. "
                    f"Split the work or exclude large files (e.g. lockfiles, CHANGELOG.md) "
                    f"instead of overriding past OS argv limits (T-1004)."
                )
                _log_rejected(msg)
                raise ValueError(msg)


def _get_channel_system_prompt(model: str) -> str:
    if model in ("flash", "pro", "deepseek"):
        channel = "deepseek"
    elif model in ("minimax", "m3"):
        channel = "minimax"
    elif model.startswith("gemini-") or model in ("agy", "antigravity"):
        # agy IS Gemini 3.1 Pro under the hood — same vendor, same template
        # file (templates/system-prompts/gemini.md). Keep the template file
        # name as "gemini"; only the MODELS registration changed.
        channel = "gemini"
    else:
        channel = model
        
    try:
        p = Path(__file__).parent.parent / "templates" / "system-prompts" / f"{channel}.md"
        if p.exists():
            return p.read_text().strip() + "\n\n"
    except Exception:  # noqa: BLE001, S110
        pass
    return ""


def _load_worker_rules() -> str:
    global _worker_rules_truncated_warned
    path = AGENT_PROJECTS / "_memory" / "WORKER-RULES.md"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    key = (str(path), mtime)
    if key not in _WORKER_RULES_CACHE:
        content = path.read_text().strip()
        if not content:
            _WORKER_RULES_CACHE[key] = ""
        elif len(content) > WORKER_RULES_MAX_CHARS:
            if not _worker_rules_truncated_warned:
                print(f"WORKER-RULES.md truncated to {WORKER_RULES_MAX_CHARS} chars", file=sys.stderr)
                _worker_rules_truncated_warned = True
            _WORKER_RULES_CACHE[key] = content[:WORKER_RULES_MAX_CHARS] + "\n… (truncated)"
        else:
            _WORKER_RULES_CACHE[key] = content
    return _WORKER_RULES_CACHE[key]


def build_worker_prompt(task: str, file_specs: list, model: str | None = None) -> str:
    import repo_map
    parts = []
    if model:
        channel_prompt = _get_channel_system_prompt(model)
        if channel_prompt:
            parts.append(channel_prompt)
    parts.append(CONTEXT_DISCIPLINE_PREAMBLE)
    worker_rules = _load_worker_rules()
    if worker_rules:
        parts.append(f"## Standing worker rules (violating these fails review)\n\n{worker_rules}\n")
    parts.append(repo_map.generate_repo_map(cwd="."))
    # Prefix-cache invariant: constant text (preamble, repo map) precedes the
    # files block; the variable task text stays last.
    for path, content in file_specs:
        parts.append(f"===CURRENT FILE: {path}===\n{content}\n===END CURRENT FILE===\n")
        size = len(content.encode())
        if size >= LARGE_FILE_BYTES:
            parts.append(
                f"NOTE: file {path} is large ({_human_size(size)}) — you MUST answer "
                f"with ===PATCH: blocks for it, never a full ===FILE: rewrite "
                f"(large-file protocol).\n"
            )
    parts.append(f"Task:\n{task}\n")
    return "\n".join(parts)


def _compute_cache_hit_rate(cache: int, pin: int, provider: str) -> tuple[str, str | None]:
    """T-958: format the 'cache hit rate' shown in the worker summary.

    Evidence (established by reading call_agy_print and call_openai, not guessed):
    - agy_cli (see call_agy_print): usage.input_tokens and
      usage.cache_read_tokens are DISJOINT Anthropic-style counts -- Claude's
      Messages API usage object reports input_tokens as the fresh,
      non-cached read only; cache_read_tokens is separate and is NOT a
      subset of input_tokens. The total context actually read is their SUM.
      Using cache/pin here is unbounded (observed live: in=139518,
      cache=1363302 -> cache/pin = 977.2%, impossible).
    - openai-compat providers (call_openai; DeepSeek/MiniMax): prompt_tokens
      already includes the cached tokens as a subset
      (prompt_cache_hit_tokens + prompt_cache_miss_tokens == prompt_tokens,
      per DeepSeek's usage object), so cache/pin there IS the correct
      0-1 fraction and must not be changed.

    Returns (display_string, warning_or_None). display_string is either
    "NN.N%" or "n/a"; warning is a one-line message to log when the computed
    rate had to be discarded as out-of-range, else None.
    """
    denom = pin + cache if provider == "agy_cli" else pin
    if denom <= 0:
        return "n/a", None
    rate = cache / denom * 100
    if not (0.0 <= rate <= 100.0):
        return "n/a", (
            f"cache hit rate out of range ({rate:.1f}%) for provider={provider!r} "
            f"in={pin} cache={cache} -- printing n/a instead of a nonsense number"
        )
    return f"{rate:.1f}%", None


def _load_zwnj_guard():
    """Load scripts/zwnj_guard.py once as a single source of truth for U+200C counting."""
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "zwnj_guard.py"
    spec = importlib.util.spec_from_file_location("zwnj_guard", script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load zwnj_guard from {script_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _snapshot_zwnj_before(before_map: dict[str, str | None], paths, project_root: Path) -> None:
    """Record pre-run file contents for any path not yet snapshotted."""
    for rel in paths:
        if rel in before_map:
            continue
        p = project_root / rel
        if p.exists() and p.is_file():
            try:
                before_map[rel] = p.read_text(errors="replace")
            except OSError:
                before_map[rel] = None
        else:
            before_map[rel] = None


def _check_zwnj_regressions(
    before_map: dict[str, str | None],
    written: list,
    patched: list,
    project_root: Path,
) -> list[tuple[str, int, int]]:
    """Run scripts/zwnj_guard.check_texts() on every file written or patched this run."""
    touched = list(dict.fromkeys([p for p, _ in written] + [p for p, _, _ in patched]))
    if not touched:
        return []
    entries: list[tuple[str, str | None, str | None]] = []
    for rel in touched:
        p = project_root / rel
        if p.exists() and p.is_file():
            try:
                after_text = p.read_text(errors="replace")
            except OSError:
                after_text = None
        else:
            after_text = None
        entries.append((rel, before_map.get(rel), after_text))
    zwnj_guard = _load_zwnj_guard()
    _rc, _receipt, regressions = zwnj_guard.check_texts(entries)
    return regressions


def _format_worker_summary(written, rejected, verify_cmd, verify_status, attempt,
                            max_attempts, elapsed, summary, total_files, cost,
                            echoed_model, fail_tail, hit_rates, patched=(),
                            token_alarm: str | None = None,
                            zwnj_regressions: list[tuple[str, int, int]] | None = None,
                            fs_violations: list[dict] | None = None):
    def fmt_written(items):
        return ", ".join(f"{p} ({_human_size(sz)})" for p, sz in items) if items else "(none)"

    def fmt_patched(items):
        return ", ".join(
            f"{p} ({_human_size(sz)}, {'+' if d >= 0 else ''}{d}b)" for p, sz, d in items
        ) if items else "(none)"

    violated_map = {v["path"]: v for v in (fs_violations or ())}

    def fmt_rejected(items):
        if not items:
            return "(none)"
        parts = []
        for p, reason in items:
            if p in violated_map:
                v = violated_map[p]
                state = "restored on disk" if v.get("restored") else "RESTORE FAILED — check disk"
                parts.append(f"WROTE OUTSIDE ALLOW-LIST: {p} ({v.get('kind', 'modified')}; {state})")
            else:
                parts.append(f"REJECTED: {p} ({reason} — attempted and blocked (bytes on disk unchanged))")
        return ", ".join(parts)

    lines = []
    if fs_violations:
        v_paths = ", ".join(sorted(violated_map))
        v_details = ", ".join(
            f"{v['path']} ({v.get('kind', 'modified')}, "
            f"{'restored' if v.get('restored') else 'RESTORE FAILED'})"
            for v in sorted(violated_map.values(), key=lambda x: x["path"])
        )
        lines.append(f"status        : WROTE OUTSIDE ALLOW-LIST: {v_paths} — verify FAILED [{v_details}]")
    elif not written and not patched and (total_files > 0 or rejected):
        # Owner decree 2026-07-27 / T-1010: a run where every block was
        # rejected (e.g. forbidden large-file rewrite or allow-write mismatch)
        # must ALWAYS open with a loud failure line — never read as a quiet
        # success or a vacuous PASS.
        suffix = " (verify VACUOUS)" if verify_status == "VACUOUS" else ""
        lines.append(f"status        : ALL BLOCKS REJECTED — nothing written, this is a FAILURE{suffix}")
    if token_alarm:
        lines.append(token_alarm)
    if zwnj_regressions:
        details = ", ".join(f"{p} ({b} -> {a}, -{b - a})" for p, b, a in zwnj_regressions)
        if verify_status == "FAIL" and fail_tail and (
            "ZWNJ-GUARD" in fail_tail or "ZWNJ half-spaces were lost" in fail_tail
        ):
            lines.append(
                f"⚠️  ZWNJ REGRESSION: half-spaces (U+200C) dropped in: {details} "
                "(same finding as wo_guard.sh step 5 in verify output below)"
            )
        else:
            lines.append(
                f"⚠️  ZWNJ WARNING: half-spaces (U+200C) dropped in: {details} "
                "(worker-model generation loss — verify/restore before committing)"
            )
    lines.extend([
        f"files written : {fmt_written(written)}",
        f"files patched : {fmt_patched(patched)}",
        f"rejected      : {fmt_rejected(rejected)}",
    ])
    if verify_cmd:
        v = f"verify        : {verify_cmd} → {verify_status}"
        if verify_status != "SKIPPED":
            v += f" ({elapsed:.1f}s)   [attempt {attempt}/{max_attempts}]"
        lines.append(v)
    else:
        lines.append("verify        : (skipped — no --verify given)")
    lines.append(f"worker summary: {summary or f'worker returned {total_files} files, no summary'}")
    hr_str = ", ".join(hit_rates) if hit_rates else "0.0%"
    lines.append(f"cost          : ${cost:.6f} · model echoed: {echoed_model} · cache hit rate: {hr_str}")
    if verify_status == "FAIL" and fail_tail:
        lines.append("")
        lines.append("verify output (last 15 lines):")
        lines.append(_tail_lines(fail_tail, 15))
    return "\n".join(lines)


def _worker_delegate_inner(task: str, model: str, files_arg: str, allow_write_arg: str,
                     verify_cmd: str, retries: int, project_root: Path | None = None,
                     via: str | None = None, estimate: bool = False,
                     allow_full_rewrite: bool = False, session_key: str | None = None,
                     resume: bool = True, self_fix: bool = True,
                     no_verify_reason: str | None = None,
                     max_tokens_per_run: int | None = None,
                     unlimited_tokens_reason: str | None = None,
                     channel: str | None = None, ladder_rung: int | None = None,
                     fallback_reason: str | None = None) -> str:
    """Worker mode per DELEGATE-TOOL-DESIGN.md SPEC v1. Only the returned summary
    (≤25 lines) is meant to reach Claude's context — golden rule."""
    spec = MODELS[model]
    _effective_token_budget = _resolve_max_tokens_per_run(max_tokens_per_run)
    _worker_t0 = time.time()
    if spec["provider"] == "agy_cli":
        # agy authenticates via its own CLI session (Google AI Pro
        # subscription) — there is no env-var API key to check.
        key = ""
    else:
        key = os.environ.get(spec["key"], "")
        if not key:
            sys.exit(f"❌ {spec['key']} not set in vault .env")

    project_root = project_root or Path.cwd()
    project, commit = project_info()

    if estimate:
        # Heuristic length of prompt including files
        est_len = len(task)
        for rel in (f.strip() for f in (files_arg or "").split(",") if f.strip()):
            p = project_root / rel
            if p.exists():
                est_len += len(p.read_text())
        prompt_len = est_len // 4
        est_cost = prompt_len / 1e6 * spec["cin"] + 8192 / 1e6 * spec["cout"]
        print(f"ESTIMATE for {model} ({spec['api']}):")
        print(f"  Input tokens : ~{prompt_len} (heuristic)")
        print("  Output tokens: 8192 (assumed max)")
        print(f"  Price/1M     : in=${spec['cin']:.3f} / out=${spec['cout']:.3f}")
        print(f"  Cost USD     : ~${est_cost:.6f}")
        check_budget(project, None, print_estimate=True, model_spec=spec)

    check_budget(project, None, model_spec=spec)

    rel_files = [f.strip() for f in files_arg.split(",") if f.strip()] if files_arg else []
    allow_patterns = [p.strip() for p in allow_write_arg.split(",") if p.strip()] if allow_write_arg else []
    max_attempts = min(max(retries, 0), 2) + 1

    file_specs = []
    for rel in rel_files:
        p = project_root / rel
        content = p.read_text() if p.exists() else "(file does not exist yet)"
        file_specs.append((rel, content))

    spent_so_far = [0]
    if spec["provider"] == "gemini":
        caller = call_gemini
    elif spec["provider"] == "agy_cli":
        initial_conv_id = _get_session_conversation(session_key) if (session_key and resume) else None
        current_conv_id = [initial_conv_id]
        send_delta_only = [False]
        def caller(spec, key, history, system, max_output_tokens=8192, _root=project_root):
            # agy -p takes ONE flat text prompt, not a chat-turn array like
            # the HTTP providers. Flatten system + accumulated history
            # (retries append turns, exactly like the other providers) into
            # a single ordered text block, oldest turn first.
            if send_delta_only[0] and current_conv_id[0] is not None:
                prompt_text = history[-1]["content"]
            else:
                parts = [system + AGY_NO_TOOLS_ADDENDUM] if system else [AGY_NO_TOOLS_ADDENDUM]
                parts.extend(
                    f"[{'ASSISTANT' if m['role'] == 'assistant' else 'USER'}]\n{m['content']}"
                    for m in history
                )
                prompt_text = "\n\n".join(parts)
            if _effective_token_budget > 0 and spent_so_far[0] >= _effective_token_budget:
                raise ProviderError(
                    "agy", "BUDGET_EXCEEDED",
                    f"worker run already used {spent_so_far[0]} tokens across earlier attempts in this delegation, "
                    f"at or over the per-run budget of {_effective_token_budget} — "
                    f"aborting before spending anything on another agy call"
                )
            call_budget = (_effective_token_budget - spent_so_far[0]) if _effective_token_budget > 0 else 0
            kwargs = {}
            if current_conv_id[0] is not None:
                kwargs["conversation_id"] = current_conv_id[0]
            kwargs["max_tokens_per_run"] = call_budget
            try:
                try:
                    res = call_agy_print(prompt_text, spec["api"], _root, AGY_WORKER_TIMEOUT_S, **kwargs)
                except TypeError as te:
                    if "max_tokens_per_run" in str(te):
                        kwargs.pop("max_tokens_per_run", None)
                        res = call_agy_print(prompt_text, spec["api"], _root, AGY_WORKER_TIMEOUT_S, **kwargs)
                    else:
                        raise
            except ProviderError as e:
                if getattr(e, "status", None) == "BUDGET_EXCEEDED":
                    raise
                if current_conv_id[0] is not None:
                    if session_key:
                        _clear_worker_session(session_key)
                    current_conv_id[0] = None
                    if _effective_token_budget > 0 and spent_so_far[0] >= _effective_token_budget:
                        raise ProviderError(
                            "agy", "BUDGET_EXCEEDED",
                            f"worker run already used {spent_so_far[0]} tokens across earlier attempts in this delegation, "
                            f"at or over the per-run budget of {_effective_token_budget} — "
                            f"aborting before spending anything on another agy call"
                        )
                    retry_budget = (_effective_token_budget - spent_so_far[0]) if _effective_token_budget > 0 else 0
                    try:
                        res = call_agy_print(prompt_text, spec["api"], _root, AGY_WORKER_TIMEOUT_S, max_tokens_per_run=retry_budget)
                    except TypeError as te:
                        if "max_tokens_per_run" in str(te):
                            res = call_agy_print(prompt_text, spec["api"], _root, AGY_WORKER_TIMEOUT_S)
                        else:
                            raise
                else:
                    raise
            
            new_conv_id = res[2]
            if new_conv_id is not None:
                current_conv_id[0] = new_conv_id
                if session_key:
                    _set_session_conversation(session_key, new_conv_id)
            return res
    else:
        caller = call_openai
    # Prefix discipline: system prompt (WORKER_PROTOCOL_SYSTEM) is the constant head;
    # history is append-only for retries; files come before the task string.
    history = [{"role": "user", "content": build_worker_prompt(task, file_specs, model)}]
    total_cost = 0.0
    total_pin = total_pout = total_cache = 0
    echoed_model = spec["api"]
    hit_rates = []

    cur_channel = channel or ("agy" if spec.get("provider") == "agy_cli" else get_model_channel(model))
    cur_cost = "free" if (spec.get("provider") == "agy_cli" or (spec.get("cin", 0) == 0 and spec.get("cout", 0) == 0)) else "paid"
    written_so_far: list[tuple[str, int]] = []
    patched_so_far: list[tuple[str, int, str]] = []
    attempt_ref = [1]

    def _log_timeout(err: ProviderError) -> None:
        is_quota = bool(getattr(err, "quota_annotated", False))
        v_status = "TIMEOUT_QUOTA" if is_quota else "TIMEOUT"
        partial_written = written_so_far + [(p, sz) for p, sz, _ in patched_so_far]
        try:
            _write_worker_audit(
                model, echoed_model, project, commit, partial_written, [],
                verify_cmd, v_status, attempt_ref[0], total_cost, via=via,
                cost_unknown=False, pin=total_pin, pout=total_pout, cache=total_cache,
                latency_s=time.time() - _worker_t0, no_verify_reason=no_verify_reason,
                workdir=str(project_root.resolve()),
                channel=cur_channel, ladder_rung=ladder_rung,
                fallback_reason=fallback_reason, error_reason=str(err),
            )
        except Exception as log_err:
            logger.warning(f"Could not write {v_status} ledger row: {log_err}")

    # Snapshot non-allowed files before any runner call (NOTE-2026-09-13).
    pre_fs_snapshot, pre_fs_dirs = _snapshot_non_allowed_files(project_root, allow_patterns)
    fs_violations_by_path: dict[str, dict] = {}

    def _check_and_restore_fs():
        found = _restore_non_allowed_changes(
            project_root, allow_patterns, pre_fs_snapshot, pre_fs_dirs
        )
        for v in found:
            fs_violations_by_path[v["path"]] = v

    def call_once():
        nonlocal total_cost, total_pin, total_pout, total_cache, echoed_model
        _check_quota_before_dispatch(cur_channel, model)
        with dispatch_lock(cur_channel, cost=cur_cost):
            try:
                answer, echoed, _rid, pin, pout, cache, _cache_miss = caller(spec, key, history, WORKER_PROTOCOL_SYSTEM)
            except ProviderError as e:
                is_timeout = (getattr(e, "status", None) == "TIMEOUT") or ("timeout" in str(e).lower())
                if is_timeout:
                    _log_timeout(e)
                # Only translate into the ladder's QUOTA_EXHAUSTED protocol when this
                # dispatch actually came from a recognized worker_ladder rung (ladder_rung
                # is not None). A model that isn't on the configured $0 ladder keeps the
                # pre-existing owner-decree-2026-07-27 "no automatic paid fallback"
                # behavior unchanged, even when its error text happens to mention quota.
                if ladder_rung is not None:
                    if is_timeout:
                        _record_channel_quota_exhausted(cur_channel, model, resets_in=None)
                        raise QuotaExhaustedError(format_quota_exhausted(cur_channel, model, None)) from e
                    resets_in = _parse_reset_duration(str(e))
                    if resets_in or any(k in str(e).lower() for k in ("quota", "exhausted", "rate limit", "429")):
                        _record_channel_quota_exhausted(cur_channel, model, resets_in=resets_in)
                        raise QuotaExhaustedError(format_quota_exhausted(cur_channel, model, resets_in)) from e
                raise
            finally:
                _check_and_restore_fs()

        total_cost += compute_token_cost(spec, pin, pout, cache)
        total_pin += pin
        total_pout += pout
        total_cache += cache
        spent_so_far[0] += pin + pout + cache

        echoed_model = echoed or echoed_model
        if pin > 0 or cache > 0:
            rate_str, warning = _compute_cache_hit_rate(cache, pin, spec["provider"])
            if warning:
                logger.warning(warning)
            hit_rates.append(rate_str)
        return answer

    answer = call_once()
    files, patches, summary = parse_worker_response(answer)
    if not files and not patches:
        # Protocol failure: exactly one automatic re-prompt, then fail loudly.
        history.append({"role": "assistant", "content": answer})
        history.append({"role": "user",
                        "content": "your output did not follow the FILE/PATCH protocol, re-emit"})
        answer = call_once()
        files, patches, summary = parse_worker_response(answer)
        if not files and not patches:
            sys.exit("❌ worker returned no ===FILE=== or ===PATCH=== blocks after "
                     "one re-prompt — protocol failure")
    history.append({"role": "assistant", "content": answer})

    zwnj_before: dict[str, str | None] = {}
    _snapshot_zwnj_before(
        zwnj_before,
        [p for p, _ in files] + [p for p, _, _ in patches],
        project_root,
    )
    written, rejected = _write_files(files, project_root, allow_patterns, allow_full_rewrite)
    patched, patch_rejected = _apply_patches(patches, project_root, allow_patterns)
    written_so_far.extend(written)
    patched_so_far.extend(patched)
    rejected.extend(patch_rejected)
    total_files = len(files) + len(patches)

    attempt = 1
    verify_status, elapsed, fail_output = "SKIPPED", 0.0, ""
    if verify_cmd:
        verify_max_attempts = max_attempts
        if spec["provider"] == "agy_cli":
            verify_max_attempts = min(max_attempts, 2) if self_fix else 1
            
        while True:
            ok, output, elapsed, returncode = run_verify(verify_cmd, project_root)
            verify_status = "PASS" if ok else "FAIL"
            if ok or attempt >= verify_max_attempts:
                fail_output = output if not ok else ""
                break
            
            if spec["provider"] == "agy_cli":
                tail = _redact(output[-4000:])
                content = (f"verify command failed: {verify_cmd}\n"
                           f"exit code: {returncode}\n"
                           f"output (last ~4000 chars):\n{tail}\n\n"
                           f"Fix the files and re-emit the full FILE/PATCH protocol.")
                history.append({"role": "user", "content": content})
                send_delta_only[0] = True
                try:
                    attempt += 1
                    attempt_ref[0] = attempt
                    answer = call_once()
                finally:
                    send_delta_only[0] = False
            else:
                history.append({"role": "user",
                                "content": f"verify failed:\n{_tail_lines(output, 40)}\n"
                                           f"fix the files and re-emit the full FILE/PATCH protocol."})
                attempt += 1
                attempt_ref[0] = attempt
                answer = call_once()
                
            history.append({"role": "assistant", "content": answer})
            retry_files, retry_patches, retry_summary = parse_worker_response(answer)
            if retry_summary:
                summary = retry_summary
            if retry_files or retry_patches:
                _snapshot_zwnj_before(
                    zwnj_before,
                    [p for p, _ in retry_files] + [p for p, _, _ in retry_patches],
                    project_root,
                )
                more_written, more_rejected = _write_files(retry_files, project_root, allow_patterns, allow_full_rewrite)
                more_patched, more_patch_rejected = _apply_patches(retry_patches, project_root, allow_patterns)
                more_rejected.extend(more_patch_rejected)
                written.extend(more_written)
                patched.extend(more_patched)
                written_so_far.extend(more_written)
                patched_so_far.extend(more_patched)
                rejected.extend(more_rejected)
                total_files += len(retry_files) + len(retry_patches)

    # T-1010: a verify command that passed over an unchanged tree because every
    # attempted write was rejected is vacuous, never a PASS.
    if not written and not patched and rejected and verify_status == "PASS":
        verify_status = "VACUOUS"

    # NOTE-2026-09-13: any direct filesystem write outside --allow-write is a
    # hard verify failure even when --verify would otherwise pass (or was skipped).
    fs_violations = sorted(fs_violations_by_path.values(), key=lambda v: v["path"])
    violated_paths = [v["path"] for v in fs_violations]
    if fs_violations:
        verify_status = "WROTE_OUTSIDE_ALLOW_LIST"

    project, commit = project_info()
    
    self_fix_rounds = 0
    self_fix_outcome = "skipped"
    if spec["provider"] == "agy_cli" and self_fix and attempt > 1:
        self_fix_rounds = 1
        self_fix_outcome = "fixed" if verify_status == "PASS" else "failed"

    # agy-only: surface the live conversation id + agy's own num_turns/duration
    # from the LAST call_agy_print() this invocation made, so the ledger row
    # itself is proof of warm-session reuse (D1: "Record num_turns and
    # duration_seconds") — not just the printed cache-hit-rate summary line.
    agy_conversation_id = current_conv_id[0] if spec["provider"] == "agy_cli" else None
    agy_num_turns = _LAST_AGY_NUM_TURNS if spec["provider"] == "agy_cli" else None
    agy_duration_s = _LAST_AGY_DURATION_S if spec["provider"] == "agy_cli" else None

    # Patched files are audited alongside written ones (path + resulting size);
    # the per-patch delta is a summary-only detail.
    audit_written = written + [(p, sz) for p, sz, _ in patched]
    # agy: $0 by subscription, tokens real — NOT cost_unknown (was a stale zero-tokens bug)
    _worker_latency_s = time.time() - _worker_t0
    _worker_eq_cost, _worker_eq_basis = compute_cost_equiv(
        model, spec.get("quota_channel"), total_pin, total_pout, total_cache)
    _write_worker_audit(model, echoed_model, project, commit, audit_written, rejected,
                        verify_cmd, verify_status, attempt, total_cost, via=via,
                        cost_unknown=False, self_fix_rounds=self_fix_rounds, self_fix_outcome=self_fix_outcome,
                        agy_conversation_id=agy_conversation_id, agy_num_turns=agy_num_turns,
                        agy_duration_s=agy_duration_s, pin=total_pin, pout=total_pout, cache=total_cache,
                        latency_s=_worker_latency_s, cost_usd_equiv=_worker_eq_cost,
                        cost_equiv_basis=_worker_eq_basis, no_verify_reason=no_verify_reason,
                        workdir=str(project_root.resolve()),
                        channel=cur_channel, ladder_rung=ladder_rung, fallback_reason=fallback_reason,
                        max_tokens_per_run=_effective_token_budget,
                        unlimited_tokens_reason=unlimited_tokens_reason,
                        scope_violations=violated_paths)

    _run_total_tokens = total_pin + total_pout + total_cache
    _token_alarm = None
    if _effective_token_budget > 0 and _run_total_tokens > _effective_token_budget:
        _token_alarm = (f"⚠️  TOKEN ALARM: this run used {_run_total_tokens:,} tokens, "
                        f"over the per-run budget of {_effective_token_budget:,} "
                        f"(AI_ROUTER_MAX_TOKENS_PER_RUN). This is NOT a normal small run — "
                        f"treat the result with the same suspicion as a runaway.")

    zwnj_regressions = _check_zwnj_regressions(zwnj_before, written, patched, project_root)

    return _format_worker_summary(written, rejected, verify_cmd, verify_status, attempt,
                                  verify_max_attempts if verify_cmd else max_attempts,
                                  elapsed, summary, total_files, total_cost,
                                  echoed_model, fail_output, hit_rates, patched=patched,
                                  token_alarm=_token_alarm,
                                  zwnj_regressions=zwnj_regressions,
                                  fs_violations=fs_violations)


def _write_worker_audit(model, echoed, project, commit, written, rejected,
                        verify_cmd, verify_status, attempts, cost, via=None,
                        cost_unknown=False, self_fix_rounds=0, self_fix_outcome="skipped",
                        agy_conversation_id=None, agy_num_turns=None, agy_duration_s=None,
                        pin=0, pout=0, cache=0, latency_s=None, cost_usd_equiv=None,
                        cost_equiv_basis=None, no_verify_reason=None, workdir=None,
                        channel=None, ladder_rung=None, fallback_reason=None,
                        error_reason=None, max_tokens_per_run=None,
                        unlimited_tokens_reason=None,
                        scope_violations=None):
    audit_file = AUDIT
    audit_file.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "model_asked": model, "model_echoed": echoed,
        "session": None, "project": project, "commit": commit,
        # Raw token counts across every call this delegation made (initial +
        # any protocol/self-fix retries) — same field names as the chat-mode
        # ledger (_write_audit's "in"/"out"/"cache"). Was always 0/0/0 for
        # agy before D1 fixed call_agy_print()'s token accounting.
        "in": pin, "out": pout, "cache": cache,
        "cost_usd": round(cost, 6), "cached": False,
        "mode": "worker",
        "workdir": workdir,
        "files_written": [p for p, _ in written],
        "files_rejected": [p for p, _ in rejected],
        "rejection_reasons": [
            {"path": p, "reason": reason, "category": _classify_rejection(reason)}
            for p, reason in rejected
        ],
        "verify_cmd": verify_cmd, "verify_status": verify_status,
        "verify_present": verify_status not in ("SKIPPED", "TIMEOUT", "TIMEOUT_QUOTA", "REJECTED"),
        "no_verify_reason": no_verify_reason,
        "max_tokens_per_run": max_tokens_per_run,
        "unlimited_tokens_reason": unlimited_tokens_reason,
        "files_written_count": len(written),
        "attempts": attempts,
        "self_fix_rounds": self_fix_rounds,
        "self_fix_outcome": self_fix_outcome,
    }
    # For standalone worker delegate, use MODELS quota channel if not explicitly provided
    q_channel = MODELS.get(model, {}).get("quota_channel") if model in MODELS else None
    if q_channel:
        rec["quota_channel"] = q_channel
    rec["channel"] = channel or q_channel or get_model_channel(model)
    rec["ladder_rung"] = ladder_rung
    rec["fallback_reason"] = fallback_reason

    if via is not None:
        rec["via"] = via
    if cost_unknown:
        rec["cost_unknown"] = True
    # agy-only warm-session proof fields (D1/D2): the live conversation id and
    # agy's own reported num_turns/duration_seconds for the last call this
    # delegation made — absent entirely for non-agy providers.
    if agy_conversation_id is not None:
        rec["agy_conversation_id"] = agy_conversation_id
    if agy_num_turns is not None:
        rec["agy_num_turns"] = agy_num_turns
    if agy_duration_s is not None:
        rec["agy_duration_s"] = agy_duration_s
    if latency_s is not None:
        rec["latency_s"] = latency_s
    if cost_usd_equiv is not None:
        rec["cost_usd_equiv"] = cost_usd_equiv
    if scope_violations:
        rec["scope_violations"] = list(scope_violations)
        rec["scope_violation_count"] = len(scope_violations)
    if cost_equiv_basis is not None:
        rec["cost_equiv_basis"] = cost_equiv_basis
    if error_reason is not None:
        rec["error_reason"] = _redact(error_reason)
    with audit_file.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")


def _env_gate_allows(req_env: str | None) -> bool:
    """Gate a ladder rung behind an env var.

    When unset: default ON for interactive runs (TTY, not CI/unattended),
    OFF when unattended so overnight/background jobs never drain premium quota.
    """
    if not req_env:
        return True
    val = os.environ.get(req_env)
    if val is not None:
        return val.strip().lower() not in ("", "0", "false", "no", "off")
    if os.environ.get("CI") or os.environ.get("AI_ROUTER_UNATTENDED"):
        return False
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _emit_ladder_hop(prev_channel: str, prev_model: str, prev_resets: str | None,
                     cur_channel: str, cur_model: str, cur_cost: str | None,
                     exhausted: bool = True) -> None:
    if exhausted:
        r_part = f"resets ~{prev_resets}" if (prev_resets and not prev_resets.startswith("~")) else (
            f"resets {prev_resets}" if prev_resets else "resets unknown"
        )
        msg = f"⚠️  {prev_channel}/{prev_model} exhausted ({r_part}) → falling back to {cur_channel}/{cur_model}"
    else:
        quota_note = " (CONSUMES CLAUDE QUOTA)" if cur_cost == "claude-subscription" else ""
        msg = f"⚠️  {prev_channel}/{prev_model} unavailable → falling back to {cur_channel} {cur_model}{quota_note}"
    print(msg, file=sys.stderr)


def worker_delegate(task: str, model: str, files_arg: str, allow_write_arg: str,
                     verify_cmd: str, retries: int, project_root: Path | None = None,
                     via: str | None = None, estimate: bool = False,
                     allow_full_rewrite: bool = False, session_key: str | None = None,
                     resume: bool = True, self_fix: bool = True,
                     no_verify_reason: str | None = None, max_files: int | None = None,
                     max_input_bytes: int | None = None,
                     max_tokens_per_run: int | None = None,
                     unlimited_tokens_reason: str | None = None) -> str:
    _enforce_verify_and_cap(files_arg, allow_write_arg, verify_cmd, no_verify_reason,
                            max_files, project_root, max_input_bytes,
                            model=model, via=via,
                            task_text=task,
                            max_tokens_per_run=max_tokens_per_run,
                            unlimited_tokens_reason=unlimited_tokens_reason)
    # Resolve here, not only in the CLI: `agy` stopped being a MODELS key when
    # the catalog was opened (it is now an ALIAS for gemini-3.1-pro-high), and
    # callers that bypass the CLI — the MCP server above all — hand us the raw
    # alias. resolve_model() is idempotent, so a canonical name passes through.
    resolved_requested = resolve_model(model)
    ch = get_model_channel(resolved_requested)
    if not is_channel_enabled(ch):
        msg = f"channel {ch} disabled in channels.json"
        print(msg)
        logger.warning(msg)
        raise ValueError(f"All candidates disabled (last tried: {ch})")

    policy = load_delegation_policy()
    ladder = policy.get("worker_ladder", [])
    never_auto = policy.get("never_auto", [])

    matched_idx = None
    for idx, rung in enumerate(ladder):
        try:
            if resolve_model(rung.get("model", "")) == resolved_requested:
                matched_idx = idx
                break
        except Exception:
            if rung.get("model") == model:
                matched_idx = idx
                break

    if matched_idx is not None:
        candidate_rungs = list(range(matched_idx, len(ladder)))
    else:
        candidate_rungs = [None]

    last_exc = None
    fallback_reason = None
    pending_hop: tuple[str, str, str | None, bool] | None = None
    for rung_idx in candidate_rungs:
        if rung_idx is None:
            cur_model = resolved_requested
            cur_channel = ch
            cur_cost = None
        else:
            cur_rung = ladder[rung_idx]
            cur_model = resolve_model(cur_rung["model"])
            cur_channel = cur_rung["channel"]
            cur_cost = cur_rung.get("cost")
            if any(fnmatch.fnmatch(cur_rung.get("model", ""), pat) for pat in never_auto):
                continue
            if not _env_gate_allows(cur_rung.get("requires_env")):
                continue

        if pending_hop is not None:
            p_ch, p_mod, p_resets, p_exh = pending_hop
            _emit_ladder_hop(p_ch, p_mod, p_resets, cur_channel, cur_model, cur_cost, exhausted=p_exh)
            pending_hop = None

        try:
            return _worker_delegate_inner(
                task, cur_model, files_arg, allow_write_arg, verify_cmd, retries,
                project_root, via, estimate, allow_full_rewrite, session_key, resume, self_fix,
                no_verify_reason=no_verify_reason, max_tokens_per_run=max_tokens_per_run,
                unlimited_tokens_reason=unlimited_tokens_reason,
                channel=cur_channel, ladder_rung=rung_idx, fallback_reason=fallback_reason
            )
        except QuotaExhaustedError as e:
            last_exc = e
            fallback_reason = f"quota_exhausted: {cur_channel}/{cur_model}"
            pending_hop = (cur_channel, cur_model, _parse_reset_duration(str(e)), True)
            continue
        except ProviderError as e:
            # Same scoping as call_once(): a model that isn't on a recognized
            # worker_ladder rung (rung_idx is None) keeps the pre-existing
            # owner-decree-2026-07-27 "no automatic paid fallback" behavior,
            # unchanged even for a quota-shaped error.
            if rung_idx is not None:
                if "timeout" in str(e).lower():
                    _record_channel_quota_exhausted(cur_channel, cur_model, resets_in=None)
                    last_exc = QuotaExhaustedError(format_quota_exhausted(cur_channel, cur_model, None))
                    fallback_reason = f"quota_exhausted: {cur_channel}/{cur_model}"
                    pending_hop = (cur_channel, cur_model, None, True)
                    continue
                resets_in = _parse_reset_duration(str(e))
                if resets_in or any(k in str(e).lower() for k in ("quota", "exhausted", "rate limit", "429")):
                    _record_channel_quota_exhausted(cur_channel, cur_model, resets_in=resets_in)
                    last_exc = QuotaExhaustedError(format_quota_exhausted(cur_channel, cur_model, resets_in))
                    fallback_reason = f"quota_exhausted: {cur_channel}/{cur_model}"
                    pending_hop = (cur_channel, cur_model, resets_in, True)
                    continue
            raise ValueError(
                f"{cur_model} unavailable ({e}). No automatic paid fallback (owner "
                f"decree 2026-07-27). Re-run explicitly with model='flash'|'pro'"
                f"|'minimax' if you accept the spend."
            ) from e

    if last_exc:
        raise last_exc

def _delegate_inner(prompt: str, model: str, session: str = "", system: str = "",
             use_cache: bool = True, max_output_tokens: int = 8192,
             via: str | None = None, estimate: bool = False,
             web_search: bool = True, max_tool_calls: int = XAI_MAX_TOOL_CALLS) -> str:
    model = resolve_model(model)  # same reason as worker_delegate(): aliases reach here too
    spec = MODELS[model]
    if spec["provider"] == "agy_cli":
        # Same reason as the worker path: agy authenticates through its own CLI
        # session against the Google AI Pro subscription, so there is no env-var
        # API key. Without this branch every agy model failed here with an empty
        # key name ("❌  not set in vault .env"), which made the free Claude pool
        # unreachable from the chat/route path even after the catalog was opened.
        key = ""
    else:
        key = os.environ.get(spec["key"], "")
        if not key:
            sys.exit(f"❌ {spec['key']} not set in vault .env")

    project, commit = project_info()

    if estimate:
        prompt_len = len(prompt + system) // 4
        est_cost = prompt_len / 1e6 * spec["cin"] + max_output_tokens / 1e6 * spec["cout"]
        print(f"ESTIMATE for {model} ({spec['api']}):")
        print(f"  Input tokens : ~{prompt_len} (heuristic)")
        print(f"  Output tokens: {max_output_tokens} (assumed max)")
        print(f"  Price/1M     : in=${spec['cin']:.3f} / out=${spec['cout']:.3f}")
        print(f"  Cost USD     : ~${est_cost:.6f}")
        check_budget(project, session, print_estimate=True, model_spec=spec)

    check_budget(project, session, model_spec=spec)

    if spec["provider"] == "agy_cli":
        _check_quota_before_dispatch("agy", model)

    # Exact-hash cache: only for stateless one-shots (a --session call is a
    # multi-turn conversation, never safe to serve from a single cached turn).
    cache_key = cache_make_key(model, system, prompt, max_output_tokens) if (use_cache and not session) else None
    if cache_key:
        hit = cache_get(cache_key)
        if hit is not None:
            print(f"⚡ cache HIT ({model}, {spec['api']}) — $0.000000, 0.00s")
            _write_audit(model, spec["api"], None, session, project, commit,
                         0, 0, 0, 0.0, 0.0, cached=True, via=via)
            return hit

    history = load_history(session) if session else []
    history.append({"role": "user", "content": prompt})

    print(f"→ delegating to {model} ({spec['api']}) via {spec['url']}"
          + (f"  [session: {session}, {len(history)} msgs]" if session else ""))
    logger.debug(f"key: set (len={len(key)})")

    t0 = time.time()
    if spec["provider"] == "gemini":
        caller = call_gemini
    elif spec["provider"] == "xai":
        def caller(s, k, h, sy, max_output_tokens=8192):
            return call_xai_responses(s, k, h, sy, max_output_tokens=max_output_tokens,
                                       web_search=web_search, max_tool_calls=max_tool_calls)
    elif spec["provider"] == "agy_cli":
        def caller(s, k, h, sy, max_output_tokens=8192):
            # agy -p takes ONE flat text prompt, not a chat-turn array. Flatten
            # system + history into a single ordered block, oldest turn first —
            # same shape the worker path uses. No AGY_NO_TOOLS_ADDENDUM here:
            # that addendum exists to keep the worker protocol's file-writing
            # discipline, and this is a plain chat call with no such protocol.
            parts = [sy] if sy else []
            parts.extend(
                f"[{'ASSISTANT' if m['role'] == 'assistant' else 'USER'}]\n{m['content']}"
                for m in h
            )
            return call_agy_print("\n\n".join(parts), s["api"], Path.cwd())
    else:
        caller = call_openai
    answer, echoed, rid, pin, pout, cache, cache_miss = caller(
        spec, key, history, system, max_output_tokens=max_output_tokens)

    dt_s = time.time() - t0

    true_cost = _pop_last_true_cost()
    web_search_calls = None
    if true_cost is not None:
        cost = true_cost["cost_usd"]
        web_search_calls = true_cost["web_search_calls"]
    else:
        cost = compute_token_cost(spec, pin, pout, cache)

    print(format_proof(echoed, rid, pin, pout, cache, cost, dt_s, spec["cin"] == 0))

    if session:
        history.append({"role": "assistant", "content": answer})
        save_history(session, history)

    if cache_key:
        cache_put(cache_key, model, prompt, answer)

    eq_cost, eq_basis = compute_cost_equiv(model, spec.get("quota_channel"), pin, pout, cache)
    _write_audit(model, echoed, rid, session, project, commit, pin, pout,
                 cache, cost, dt_s, cached=False, via=via, cache_miss=cache_miss,
                 web_search_calls=web_search_calls, cost_usd_equiv=eq_cost,
                 cost_equiv_basis=eq_basis)
    return answer


def format_proof(echoed: str, rid: str, pin: int, pout: int, cache: int, cost: float, dt_s: float, is_free: bool) -> str:
    hit_rate = f" ({cache/pin*100:.1f}%)" if pin > 0 else ""
    free_str = "  (FREE tier)" if is_free else ""
    return (
        "\n===== PROOF (from provider's server) =====\n"
        f"model echoed : {echoed}\n"
        f"response id  : {rid}\n"
        f"usage        : in={pin} out={pout} cache={cache}{hit_rate}\n"
        f"cost         : ${cost:.6f}{free_str}\n"
        f"latency      : {dt_s:.2f}s\n"
        "==========================================\n"
    )


def get_last_cost() -> float:
    """Read the cost_usd of the audit line delegate() just wrote. Synchronous,
    single-call-at-a-time server: the last line is always ours."""
    if not AUDIT.exists():
        return 0.0
    lines = AUDIT.read_text().strip().splitlines()
    if not lines:
        return 0.0
    return json.loads(lines[-1]).get("cost_usd", 0.0)


def delegate(prompt: str, model: str, session: str = "", system: str = "",
             use_cache: bool = True, max_output_tokens: int = 8192,
             via: str | None = None, estimate: bool = False,
             web_search: bool = True, max_tool_calls: int = XAI_MAX_TOOL_CALLS) -> str:
    ch = get_model_channel(model)
    if not is_channel_enabled(ch):
        msg = f"channel {ch} disabled in channels.json"
        print(msg)
        logger.warning(msg)
        raise ValueError(f"All candidates disabled (last tried: {ch})")

    try:
        return _delegate_inner(prompt, model, session, system, use_cache, max_output_tokens, via, estimate, web_search, max_tool_calls)
    except ProviderError as e:
        # Owner decree 2026-07-27: no automatic fallback of any kind — see
        # the identical rationale in worker_delegate() above.
        raise ValueError(
            f"{model} unavailable ({e}). No automatic paid fallback (owner "
            f"decree 2026-07-27). Re-run explicitly with model='flash'|'pro'"
            f"|'minimax' if you accept the spend."
        ) from e

def _write_agent_audit(model, echoed, project, commit, files_changed_count, verify_status, cost_usd, cost_unknown, quota_channel, via=None, runner=None, exit_code=None, run_id=None, premium_requests=None, latency_s=None, cost_usd_equiv=None, cost_equiv_basis=None, no_verify_reason=None, scope_violations=None):
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "model_asked": model, "model_echoed": echoed,
        "session": None, "project": project, "commit": commit,
        "cost_usd": round(cost_usd, 6), "cached": False,
        "mode": "agent",
        "runner": runner,
        "files_changed_count": files_changed_count,
        "verify_status": verify_status,
        "verify_present": verify_status != "SKIPPED",
        "no_verify_reason": no_verify_reason,
        "files_written_count": files_changed_count,
        "quota_channel": quota_channel,
    }
    if premium_requests is not None:
        rec["premium_requests"] = premium_requests
    if exit_code not in (0, None):
        rec["runner_exit"] = exit_code
    if run_id:
        rec["run_id"] = run_id
    if cost_unknown:
        rec["cost_unknown"] = True
    if latency_s is not None:
        rec["latency_s"] = latency_s
    if cost_usd_equiv is not None:
        rec["cost_usd_equiv"] = cost_usd_equiv
    if cost_equiv_basis is not None:
        rec["cost_equiv_basis"] = cost_equiv_basis
    if scope_violations:
        rec["scope_violations"] = list(scope_violations)
        rec["scope_violation_count"] = len(scope_violations)
    if via is not None:
        rec["via"] = via
    with AUDIT.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")


def agent_delegate(task: str, runner: str = "agy", model: str | None = None, workdir: str | Path | None = None, verify_cmd: str = "", via: str | None = None, estimate: bool = False, timeout_s: int = 600, no_verify_reason: str | None = None, is_research: bool = False) -> str:
    import signal
    import tempfile

    import repo_map
    
    project_root = Path(workdir) if workdir else Path.cwd()
    project, commit = project_info()

    if not is_channel_enabled(runner):
        msg = f"channel {runner} disabled in channels.json"
        print(msg)
        logger.warning(msg)
        raise ValueError(f"All candidates disabled (last tried: {runner})")

    if model and "claude" in model.lower() and runner != "copilot":
        # The ban exists because Claude via the Anthropic sub double-bills; the
        # copilot runner bills Claude as Copilot premium requests instead.
        raise ValueError("Claude models are banned inside delegate (subscription-billed; routing them here double-bills)")

    if runner == "agy":
        try:
            model_name = resolve_model(model) if model else resolve_model(router_default("agent"))
        except ValueError as e:
            raise ValueError(f"Unknown agy model: {model} ({e})") from e
        provider_model = MODELS.get(model_name)
        if not provider_model:
            raise ValueError(f"Unknown agy model: {model_name}")
        quota_channel = provider_model.get("quota_channel", "google-ai-pro")
        spec = provider_model
    elif runner == "codewhale":
        model_name = model or "flash"
        if model_name not in ["flash", "minimax"]:
            if model_name in ALIASES and ALIASES[model_name] in ["flash", "minimax"]:
                model_name = ALIASES[model_name]
            else:
                raise ValueError("codewhale runner only supports 'flash' or 'minimax' models")
        
        provider_model = MODELS[model_name]
        quota_channel = provider_model.get("quota_channel", f"{model_name}-api")
        spec = provider_model
    elif runner == "codex":
        model_name = model or "gpt-5.1-codex"
        quota_channel = "chatgpt-sub"
        spec = {"api": model_name, "quota_channel": quota_channel, "cin": 0, "cout": 0}
    elif runner == "copilot":
        # gpt-5-mini bills at 0x premium on Copilot Pro (see
        # copilot_multipliers.json in the data dir for the live table);
        # escalate per-task via --model gpt-5 / claude-sonnet-4.5.
        model_name = model or "gpt-5-mini"
        quota_channel = "copilot-sub"
        spec = {"api": model_name, "quota_channel": quota_channel, "cin": 0, "cout": 0}
    else:
        raise ValueError("runner must be 'agy', 'codewhale', 'codex', or 'copilot'")

    channel_prompt = _get_channel_system_prompt(model_name)
    task = f"{channel_prompt}{CONTEXT_DISCIPLINE_PREAMBLE}\n{repo_map.generate_repo_map(str(project_root))}\nTask:\n{task}"

    if estimate:
        print(f"ESTIMATE for {runner} ({model_name}):")
        print(f"  Quota channel: {quota_channel}")
        check_budget(project, None, print_estimate=True, model_spec=spec)
        return "estimate only"

    _enforce_verify_and_cap("", "", verify_cmd, no_verify_reason, None,
                            is_research=is_research)

    check_budget(project, None, model_spec=spec)

    def _git_status():
        try:
            return subprocess.run(["git", "-C", str(project_root), "status", "--porcelain"], capture_output=True, text=True, timeout=GIT_TIMEOUT).stdout.strip()  # noqa: PLW1510
        except Exception:  # noqa: BLE001
            return ""

    def _is_git_repo():
        try:
            r = subprocess.run(["git", "-C", str(project_root), "rev-parse", "--is-inside-work-tree"],  # noqa: PLW1510
                               capture_output=True, text=True, timeout=GIT_TIMEOUT)
            return r.returncode == 0 and r.stdout.strip() == "true"
        except Exception:  # noqa: BLE001
            return False

    def _fs_snapshot():
        # Fallback change-detection for a NON-git workdir. git status sees
        # nothing outside a repo, so without this the router reported 0 files
        # changed even when the runner wrote — the false "agy hallucinated"
        # signal (2026-07-21). Map each file to (size, mtime_ns); .git skipped.
        snap = {}
        for root, dirs, files in os.walk(project_root):
            if ".git" in dirs:
                dirs.remove(".git")
            for fn in files:
                p = Path(root) / fn
                try:
                    st = p.stat()
                    snap[str(p.relative_to(project_root))] = (st.st_size, st.st_mtime_ns)
                except OSError:
                    pass
        return snap

    git_mode = _is_git_repo()
    status_before = _git_status() if git_mode else ""
    snap_before = {} if git_mode else _fs_snapshot()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    stdout_fd, stdout_path = tempfile.mkstemp(dir=str(DATA_DIR), prefix="agent_", suffix=".log")
    os.close(stdout_fd)

    run_env = {**os.environ, "AI_ROUTER_IN_WORKER": "1"}
    if runner == "agy":
        # agy print mode kills any run whose next response exceeds
        # --print-timeout (default 5m) — size it to our own timeout.
        # --dangerously-skip-permissions: since agy 1.1.3 (2026-07-16),
        # accept-edits no longer auto-approves write_file/command in print
        # mode — every headless run died in 18-41s with "permission check
        # failed ... auto-denied". agy has no settings file for scoped
        # allow-rules (verified: no ~/.agy or ~/.config/agy), so the
        # documented skip flag is the only headless path; router-managed
        # launches only, never interactive sessions.
        # --add-dir <project_root>: WITHOUT it, agy (antigravity-cli) does not
        # reliably write to the cwd we hand it — it non-deterministically
        # sandboxes writes into ~/.gemini/antigravity-cli/scratch/ and then
        # reports success, so the file never reaches the target and the router
        # sees 0 changes. This was the real "agy did the work but 0 files
        # changed / fabricated hash" signal (verified 2026-07-21: file landed
        # in scratch, not cwd). Binding the workdir into agy's workspace makes
        # it write there; probed git + non-git workdirs, 3/3 landed in cwd.
        # No --effort here either, same reason as call_agy_print(): the effort
        # level is part of the model id, and agy rejects the flag outright for
        # the Claude ids. `provider_model["api"]` already carries it.
        agy_bin = _require_cli_bin("agy")
        cmd = [agy_bin, "-p", task, "--model", provider_model["api"], "--mode", "accept-edits",
               "--dangerously-skip-permissions", "--add-dir", str(project_root),
               "--print-timeout", f"{timeout_s}s"]
    elif runner == "codewhale":
        # Flags verified against `codewhale exec --auto --help` (2026-07-14):
        # plain exec is a one-shot text reply; --auto enables tool-backed agent
        # mode, --json emits a machine-readable summary, --model overrides the
        # model per run, --max-turns caps model steps. Confinement = Popen cwd
        # + global -C/--workspace; exec exposes no sandbox-mode/approval flags.
        # Live-verified 2026-07-14: --model must sit BEFORE `exec` (the CLI
        # errors otherwise, despite exec --help listing it as forwarded), and
        # the provider is chosen via CODEWHALE_PROVIDER (per `auth status`) —
        # otherwise the model name is sent to whatever provider is active.
        cw_model = MODELS["flash"]["api"] if model_name == "flash" else "minimax-m3"
        run_env["CODEWHALE_PROVIDER"] = "deepseek" if model_name == "flash" else "minimax"
        codewhale_bin = _require_cli_bin("codewhale")
        cmd = [codewhale_bin, "-C", str(project_root), "--model", cw_model,
               "exec", "--auto", "--json", "--max-turns", "50", task]
    elif runner == "codex":
        # Workdir flag is -C/--cd per openai/codex docs (grok-verified
        # 2026-07-18); binary not installed here, so this runner is
        # DELIVERED-UNSMOKED until a live `codex exec --help` confirms it.
        codex_bin = _require_cli_bin("codex")
        cmd = [codex_bin, "exec", "--cd", str(project_root), task]
    elif runner == "copilot":
        copilot_bin = _require_cli_bin("copilot")
        cmd = [copilot_bin, "-p", task, "--allow-all-tools", "--model", model_name]
        
    t0 = time.time()
    timed_out = False
    exit_code = None

    with open(stdout_path, "w") as f:
        try:
            proc = subprocess.Popen(cmd, cwd=project_root, stdout=f, stderr=subprocess.STDOUT, preexec_fn=os.setsid, env=run_env)  # noqa: PLW1509
            exit_code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait()
            timed_out = True
        except FileNotFoundError:
            sys.exit(f"❌ {runner} binary not found in PATH")

    elapsed = time.time() - t0
    
    files_changed = []
    if git_mode:
        status_after = _git_status()
        before_lines = set(status_before.splitlines())
        after_lines = set(status_after.splitlines())
        for line in (after_lines - before_lines):
            files_changed.append(line)  # noqa: PERF402
    else:
        snap_after = _fs_snapshot()
        for rel, sig in snap_after.items():
            if snap_before.get(rel) != sig:
                files_changed.append(f" A {rel}")
        for rel in set(snap_before) - set(snap_after):
            files_changed.append(f" D {rel}")

    cost_usd = 0.0
    cost_unknown = False
    run_id = None
    if runner == "codewhale":
        cost_unknown = True
        # First choice: the exec --json summary we captured. Live-verified
        # 2026-07-14: it's a pretty-printed JSON object preceded by terminal
        # escape junk, carrying status/tools but (today) no cost or session
        # id — parsed defensively anyway so future fields activate; on any
        # surprise we fall through, never invent numbers.
        try:
            content = Path(stdout_path).read_text()
            start = content.find("{")
            if start != -1:
                data = json.JSONDecoder().raw_decode(content[start:])[0]
                run_id = data.get("session_id") or data.get("sessionId")
                for key in ("cost_usd", "total_cost_usd", "cost"):
                    if isinstance(data.get(key), (int, float)):
                        cost_usd = float(data[key])
                        cost_unknown = False
                        break
        except Exception:  # noqa: BLE001, S110
            pass
        if cost_unknown:
            # Fallback: audit-log rollup, window sized to this run (metrics
            # --since takes durations like 30m; 1m would miss a long run).
            since = f"{int(elapsed // 60) + 2}m"
            try:
                r = subprocess.run([_cli_bin("codewhale") or "codewhale", "metrics", "--json", "--since", since], capture_output=True, text=True, timeout=5)  # noqa: PLW1510
                if r.returncode == 0:
                    data = json.loads(r.stdout)
                    if "cost_usd" in data:
                        cost_usd = float(data["cost_usd"])
                        cost_unknown = False
            except Exception:  # noqa: BLE001, S110
                pass

    verify_status = "SKIPPED"
    verify_elapsed = 0.0
    fail_output = ""
    if verify_cmd and not timed_out:
        ok, vout, verify_elapsed, _rc = run_verify(verify_cmd, project_root)
        verify_status = "PASS" if ok else "FAIL"
        if not ok:
            fail_output = vout
            
    if runner == "copilot":
        # Multiplier comes from the vault config (copilot_multipliers.json);
        # 0x models don't consume the monthly premium-request allowance.
        m = copilot_premium_multiplier(model_name)
        premium_req = int(m) if m == int(m) else m
    else:
        premium_req = None
            
    # Tokens are deliberately None here, so this always yields (None, None) for
    # agent mode: the runners stream stdout to a file instead of asking for
    # --output-format json, so no usage block is ever parsed. Passing an
    # invented count to make the column populate would put a fabricated number
    # in the one table we use to compare models. The call stays so the moment
    # agent mode learns to report usage, one argument change turns it on.
    _agent_eq_cost, _agent_eq_basis = compute_cost_equiv(model_name, quota_channel, None, None, 0)
    _write_agent_audit(model_name, model_name, project, commit, len(files_changed), verify_status, cost_usd, cost_unknown, quota_channel, via=via, runner=runner, exit_code=exit_code, run_id=run_id, premium_requests=premium_req, latency_s=elapsed, cost_usd_equiv=_agent_eq_cost, cost_equiv_basis=_agent_eq_basis, no_verify_reason=no_verify_reason)

    if timed_out:
        status = "TIMEOUT — process group killed"
    elif exit_code != 0:
        status = f"FAILED (exit {exit_code})"
    elif verify_status == "FAIL":
        # Exit 0 but the independent check we ran said otherwise — do not let
        # a green exit code mask a failed verify.
        status = "COMPLETED — ⚠️ VERIFY FAILED"
    elif len(files_changed) == 0 and verify_status == "SKIPPED":
        # Silent-success hole: unlike the worker path (where the router itself
        # writes the model's ===FILE=== blocks to disk), the agent path relies
        # on the CLI's own tool-calls to change files and only diffs git after.
        # A clean exit with zero filesystem changes and no independent verify
        # therefore proves nothing — the CLI may have printed a plan or a
        # fabricated success (e.g. an invented commit hash) without writing.
        # Surface it as UNVERIFIED instead of a trustworthy COMPLETED.
        status = "COMPLETED — ⚠️ 0 files changed, UNVERIFIED (runner self-report not trusted; pass --verify to confirm)"
    else:
        status = "COMPLETED"
    lines = [
        f"runner        : {runner} ({model_name})",
        f"status        : {status} ({elapsed:.1f}s)",
        f"files changed : {len(files_changed)} files",
    ]
    if run_id:
        lines.append(f"resume        : codewhale exec --resume {run_id}")
    if files_changed:
        lines.append(f"changes       : {', '.join([c.split()[-1] for c in files_changed[:3]])}" + ("..." if len(files_changed) > 3 else ""))
        
    if verify_cmd:
        lines.append(f"verify        : {verify_cmd} → {verify_status}" + (f" ({verify_elapsed:.1f}s)" if verify_status != "SKIPPED" else ""))
    else:
        lines.append("verify        : (skipped — no --verify given)")
        
    if runner == "codewhale":
        lines.append(f"cost          : {'unknown — see codewhale audit' if cost_unknown else f'${cost_usd:.6f}'}")
    
    lines.append(f"output saved  : {stdout_path}")
    
    if verify_status == "FAIL" and fail_output:
        lines.append("")
        lines.append("verify output (last 10 lines):")
        lines.append(_tail_lines(fail_output, 10))
        
    return "\n".join(lines[:25])



_SEND_TO_OWNER_BOTS = {
    "ai-router": "AI_ROUTER_BOT_TOKEN",
    "su6i-yar": "SU6I_YAR_BOT_TOKEN",
}


def send_to_owner(files: list[str], title: str, bot: str = "ai-router") -> str:
    """Send files to the owner's Telegram as documents."""
    token_env = _SEND_TO_OWNER_BOTS.get(bot)
    if not token_env:
        valid = ", ".join(_SEND_TO_OWNER_BOTS)
        raise ValueError(f"Unknown bot {bot!r}; valid choices are: {valid}")

    token = os.environ.get(token_env)
    chat_id = os.environ.get("TELEGRAM_OWNER_CHAT_ID")
    if not token or not chat_id:
        raise ValueError(f"{token_env} or TELEGRAM_OWNER_CHAT_ID not in env")

    if not files:
        raise ValueError("No files provided")

    url = f"https://api.telegram.org/bot{token}/sendDocument"
    
    first = True
    msg_ids = []

    with httpx.Client(timeout=30.0) as client:
        for filepath in files:
            p = Path(filepath)
            if not p.is_absolute():
                raise ValueError(f"Path must be absolute: {filepath}")
            if not p.is_file():
                raise ValueError(f"File not found: {filepath}")

            data = {"chat_id": chat_id}
            if first and title:
                data["caption"] = title
                first = False

            with open(p, "rb") as f:
                files_payload = {"document": (p.name, f)}
                try:
                    resp = client.post(url, data=data, files=files_payload)
                    resp.raise_for_status()
                    result = resp.json()
                except httpx.HTTPError as e:
                    err_msg = str(e).replace(token, "<redacted>")
                    raise RuntimeError(f"Telegram API error: {err_msg}") from None
            # A 200 with ok=false (or no message_id) is still a failure —
            # never report success without the message_id proof.
            msg_id = result.get("result", {}).get("message_id")
            if not result.get("ok") or msg_id is None:
                desc = str(result.get("description", "no description")).replace(token, "<redacted>")
                raise RuntimeError(f"Telegram refused {p.name}: {desc}")
            msg_ids.append(msg_id)

    try:
        rec = {
            "ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": "telegram",
            "api": "sendDocument",
            "message_ids": list(msg_ids),
            "caller": "send_to_owner",
            "kind": "",
            "outcome": "created",
        }
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass  # fail-open: audit never breaks a send

    return "message_id=" + ",".join(str(m) for m in msg_ids)


def _normalize_answers(answers: str | list[str] | tuple[str, ...] | None) -> str:
    """Normalize optional request id(s) into a comma-joined frontmatter string."""
    if not answers:
        return ""
    if isinstance(answers, str):
        parts = [part.strip() for part in answers.split(",")]
    elif isinstance(answers, (list, tuple)):
        parts = [str(item).strip() for item in answers]
    else:
        raise ValueError("'answers' must be a string, list of strings, or None")
    return ", ".join(part for part in parts if part)


def send_note(
    to_project: str,
    message: str,
    priority: str = "normal",
    subject: str = "",
    notify: bool | None = None,
    answers: str | list[str] | None = None,
) -> str:
    """Send a note to another project's inbox."""
    if priority not in ("low", "normal", "high"):
        priority = "normal"
    
    if ".." in to_project or "/" in to_project or "\\" in to_project:
        raise ValueError(f"invalid project name: {to_project}")
        
    target_root = (AGENT_PROJECTS / to_project).resolve()
    
    if not target_root.is_relative_to(AGENT_PROJECTS) or target_root == AGENT_PROJECTS:
        raise ValueError(f"invalid project path: {to_project}")
        
    if not target_root.exists() or not target_root.is_dir():
        raise ValueError(f"unknown project: {to_project}")
        
    should_notify = notify if notify is not None else (to_project == "@-github")
    
    inbox_dir = target_root / "workspace" / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    
    from_project, _ = project_info()
    
    now = dt.datetime.now().astimezone()
    slug_raw = "".join(c if (c.isascii() and c.isalnum()) else "-" for c in (subject or "note"))
    slug = re.sub(r"-+", "-", slug_raw).strip("-")[:20] or "note"
    filename = f"NOTE-{now.strftime('%Y-%m-%d-%H%M%S')}-{from_project}-{slug}.md"
    file_path = inbox_dir / filename
    
    redacted_message = _redact(message)
    
    content_note = f"""---
from: {from_project}
to: {to_project}
created: {now.isoformat(timespec='seconds')}
priority: {priority}
read: false"""
    if subject:
        content_note += f"\nsubject: {subject}"
    normalized_answers = _normalize_answers(answers)
    if normalized_answers:
        content_note += f"\nanswers: {normalized_answers}"
    content_note += f"""
---

{redacted_message}
"""
    
    file_path.write_text(content_note)
    
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": now.isoformat(timespec="seconds"),
        "mode": "note",
        "action": "send",
        "from": from_project,
        "to": to_project,
        "priority": priority,
        "bytes": len(redacted_message.encode("utf-8"))
    }
    with AUDIT.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")
        
    if should_notify:
        bot_token = os.environ.get("AI_ROUTER_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_OWNER_CHAT_ID")
        if bot_token and chat_id:
            try:
                import dashboards
                ping_text = f"🔔 note → {to_project} · from {from_project} · {priority}\n"
                if subject:
                    ping_text += f"{subject}\n"
                ping_text += redacted_message[:200]
                key_base = f"{from_project}:{subject if subject else redacted_message[:200]}"
                dedupe_key = hashlib.sha256(key_base.encode("utf-8")).hexdigest()
                dashboards.send_note_ping_deduped(ping_text, dedupe_key)
                dashboards.push_dashboard("inbox")
            except Exception as e:
                logger.warning(f"Telegram notification failed: {e}")

    return f"note sent to {to_project} inbox ({file_path.name})"


def list_notes(project: str, unread_only: bool = True, peek: bool = False):
    """List notes for a project, optionally marking them as read."""
    if ".." in project or "/" in project or "\\" in project:
        raise ValueError(f"invalid project name: {project}")
    target_root = (AGENT_PROJECTS / project).resolve()
    
    if not target_root.is_relative_to(AGENT_PROJECTS) or target_root == AGENT_PROJECTS:
        raise ValueError(f"invalid project path: {project}")
        
    inbox_dir = target_root / "workspace" / "inbox"
    if not inbox_dir.exists():
        return []
        
    notes = []
    for f in inbox_dir.glob("NOTE-*.md"):
        content_text = f.read_text()
        if content_text.startswith("---\n"):
            header_end = content_text.find("\n---\n", 4)
            if header_end != -1:
                header = content_text[4:header_end]
                meta = {}
                for line in header.split("\n"):
                    if ":" in line:
                        k, v = line.split(":", 1)
                        meta[k.strip()] = v.strip()
                if unread_only and meta.get("read") == "true":
                    continue
                notes.append((f, meta, content_text[header_end+5:]))
                
    notes.sort(key=lambda x: x[1].get("created", ""), reverse=True)
    
    if not peek and notes:
        now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        for f, meta, _ in notes:
            old_content = f.read_text()
            new_content = old_content.replace("\nread: false", "\nread: true", 1)
            f.write_text(new_content)
            
            AUDIT.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "ts": now,
                "mode": "note",
                "action": "read",
                "from": meta.get("from", "unknown"),
                "to": project,
            }
            with AUDIT.open("a") as fh:
                fh.write(json.dumps(rec) + "\n")
                
    return notes


def parse_task_note_file(path: Path) -> dict:
    content = path.read_text()
    meta = {}
    body = content
    if content.startswith("---\n"):
        header_end = content.find("\n---\n", 4)
        if header_end != -1:
            header = content[4:header_end]
            for line in header.split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            body = content[header_end+5:].strip()

    repo = None
    goal_lines = []
    
    for line in body.split("\n"):
        if line.startswith("repo:"):
            repo = line[5:].strip()
        else:
            goal_lines.append(line)
            
    if not repo:
        raise ValueError("task-note body missing 'repo: <path>'")
        
    return {
        "repo": repo,
        "goal": "\n".join(goal_lines).strip(),
        "constraints": meta.get("constraints", ""),
        "priority": meta.get("priority", "normal"),
        "from_project": meta.get("from")
    }


def route_task(task_note: dict, verify_cmd: str = "") -> str:
    goal = task_note.get("goal", "")
    constraints = task_note.get("constraints", "")
    repo = task_note.get("repo")

    if not repo:
        raise ValueError("task-note missing repo")

    combined_check = (goal + " " + constraints).lower()
    for word in ("push", "git push", "merge", "git merge"):
        if word in combined_check:
            raise ValueError("route_task refuses: task-note requests push/merge, which stays behind the architect/owner gate")

    full_goal = goal
    if constraints:
        full_goal += f"\nConstraints:\n{constraints}"

    report = ""
    fallback_needed = False
    fallback_reason = ""

    try:
        report = agent_delegate(task=full_goal, runner="agy", workdir=repo, verify_cmd=verify_cmd)
        if "VERIFY FAILED" in report:
            fallback_needed = True
            fallback_reason = "verify failed"
    except (Exception, SystemExit) as e:  # noqa: BLE001
        # SystemExit covers check_budget()'s daily-cap/quota-exceeded abort
        # inside agent_delegate (sys.exit, not a raised Exception) — a quota
        # hit must fall through to the paid ladder step too, per the WO's
        # "verify fail OR free-tier quota hit" escalation trigger.
        report = f"agy run failed with exception: {e}"
        fallback_needed = True
        fallback_reason = f"exception: {e}"
        
    if fallback_needed:
        try:
            fallback_report = agent_delegate(task=full_goal, runner="codewhale", model="flash", workdir=repo, verify_cmd=verify_cmd)
            report = f"Original agy run failed ({fallback_reason}). Paid fallback used (codewhale flash):\n\n{fallback_report}"
        except Exception as e:  # noqa: BLE001
            report = f"Original agy run failed ({fallback_reason}). Paid fallback (codewhale flash) also failed: {e!s}"
            
    from_project = task_note.get("from_project")
    if from_project:
        send_note(to_project=from_project, message=report, priority=task_note.get("priority", "normal"), subject="task-note result")
        
    return report

def cmd_channels(enable_channel=None, disable_channel=None):
    channels_json = DATA_DIR / "channels.json"
    
    if enable_channel or disable_channel:
        data = {}
        if channels_json.exists():
            try:
                import json
                data = json.loads(channels_json.read_text())
            except Exception:  # noqa: BLE001, S110
                pass
        if enable_channel:
            if enable_channel not in data:
                data[enable_channel] = {}
            data[enable_channel]["enabled"] = True
            print(f"Enabled channel: {enable_channel}")
        if disable_channel:
            if disable_channel not in data:
                data[disable_channel] = {}
            data[disable_channel]["enabled"] = False
            print(f"Disabled channel: {disable_channel}")
        channels_json.write_text(json.dumps(data, indent=2))
        return

    print(f"{'CHANNEL':<15} | {'ENABLED':<8} | {'BIN/PATH':<25} | {'AUTH/NOTES'}")
    print("-" * 75)
    
    data = {}
    if channels_json.exists():
        try:
            import json
            data = json.loads(channels_json.read_text())
        except Exception:  # noqa: BLE001, S110
            pass
            
    env_disabled = [c.strip() for c in os.environ.get("AI_ROUTER_DISABLE_CHANNELS", "").split(",") if c.strip()]
    
    for ch in ["agy", "codex", "copilot", "codewhale", "google-ai-pro", "deepseek", "minimax", "grok"]:
        enabled = data.get(ch, {}).get("enabled", True)
        if ch in env_disabled:
            enabled = False
        
        enabled_str = "yes" if enabled else "NO"
        
        bin_str = "-"
        auth_str = data.get(ch, {}).get("notes", "")
        
        if ch in ("agy", "codewhale", "codex", "copilot"):
            bin_path = _cli_bin(ch)
            if bin_path:
                bin_str = bin_path
                
                if ch == "codex":
                    try:
                        r = subprocess.run([_cli_bin("codex") or "codex", "login", "status"], capture_output=True, text=True, timeout=2)  # noqa: PLW1510
                        if r.returncode == 0:
                            auth_str = r.stdout.strip().split("\n")[0]
                    except Exception:  # noqa: BLE001, S110
                        pass
                elif ch == "copilot":
                    # Copilot CLI relies on GH CLI or env vars, no native auth status command
                    auth_str = "assumed via env or GH CLI"
            else:
                bin_str = "missing"
                
        print(f"{ch:<15} | {enabled_str:<8} | {bin_str:<25} | {auth_str}")


def main():
    ap = argparse.ArgumentParser(description="Delegate a task to a grunt/free model, with proof + memory.")
    ap.add_argument("-q", "--quiet", action="store_true", help="suppress INFO logs")
    ap.add_argument("-p", "--prompt")
    ap.add_argument("--plan", help="read the prompt from this file")
    ap.add_argument("--out", help="write the answer to this file (else stdout)")
    ap.add_argument("--model", default=None,
                    help="model or alias (minimax|flash|pro|grok|agy or full names); "
                         "chat/worker default: minimax; agent mode: per-runner default")
    ap.add_argument("--session", default="", help="conversation name to remember across calls")
    ap.add_argument("--new", action="store_true", help="reset the named session before running")
    ap.add_argument("--system", default="", help="system instruction (persona / rules)")
    ap.add_argument("--audit", action="store_true", help="print the delegation ledger and exit")
    ap.add_argument("--cost", action="store_true", help="print the cost report and exit")
    ap.add_argument("--channels", action="store_true", help="list channel registry status")
    ap.add_argument("--enable", help="enable a channel in channels.json")
    ap.add_argument("--disable", help="disable a channel in channels.json")
    ap.add_argument("--cache-prune", action="store_true", help="prune old/excess cache rows and exit")
    ap.add_argument("--calibrate-quota", action="store_true", help="derive weekly token quota from a measured percentage delta")
    ap.add_argument("--channel", help="channel to calibrate for --calibrate-quota")
    ap.add_argument("--pct-before", type=float, help="quota percentage before the run")
    ap.add_argument("--pct-after", type=float, help="quota percentage after the run")
    ap.add_argument("--estimate", action="store_true", help="print estimated cost and caps, without calling the provider")
    ap.add_argument("--since", help="YYYY-MM-DD to filter cost report")
    ap.add_argument("--today", action="store_true", help="shortcut for --since today")
    ap.add_argument("--by", default="model", help="group cost report by (model|project|session|via|day)")
    ap.add_argument("--no-cache", action="store_true",
                    help="bypass the exact-hash cache (always call the provider)")
    ap.add_argument("--no-search", action="store_true",
                    help="xai models only: force the plain chat path, skip the "
                         "server-side web_search tool ($0.005/call) — default is "
                         "search ON for xai models")
    ap.add_argument("--max-tool-calls", type=int, default=XAI_MAX_TOOL_CALLS,
                    help=f"xai models only: cap server-side web_search calls per "
                         f"request (default {XAI_MAX_TOOL_CALLS} — an uncapped live "
                         f"question once made 15 calls and cost $0.389)")
    ap.add_argument("--files", default="",
                    help="worker mode: comma-separated files to read/rewrite")
    ap.add_argument("--allow-write", default="",
                    help="worker mode: comma-separated globs (relative to cwd) the "
                         "worker is allowed to write; no flag = no writes")
    ap.add_argument("--verify", default="",
                    help="worker mode: shell command run after writing (never guessed)")
    ap.add_argument("--no-verify-reason", default=None,
                     help="explicit, logged reason for running with no --verify "
                          "(docs/text-only runs only; empty/whitespace is rejected)")
    ap.add_argument("--max-files", type=int, default=None,
                     help="override AI_ROUTER_MAX_FILES_PER_RUN (default 8) for this one call")
    ap.add_argument("--max-input-bytes", type=int, default=None,
                     help="override AI_ROUTER_MAX_INPUT_BYTES_PER_RUN (default 400000) "
                          "for this one call; 0 disables the input-size cap")
    ap.add_argument("--max-tokens-per-run", type=int, default=None,
                     help="override AI_ROUTER_MAX_TOKENS_PER_RUN (default 8000000) "
                          "for this one call; 0 disables the per-run token circuit breaker (agy channel only) "
                          "and requires --unlimited-tokens-reason")
    ap.add_argument("--unlimited-tokens-reason", default=None,
                     help="required when --max-tokens-per-run 0: explicit, logged reason "
                          "for disabling the per-run token circuit breaker (empty/whitespace is rejected)")
    ap.add_argument("--retries", type=int, default=1,
                    help="worker mode: verify-failure retries (default 1, max 2)")
    ap.add_argument("--no-self-fix", action="store_true",
                    help="disable the one-round agy self-fix retry on verify failure")
    ap.add_argument("--allow-full-rewrite", action="store_true",
                    help="worker mode: bypass the large-file/shrink guard and allow a "
                         "full ===FILE: rewrite of a file >=12KB or a >50%% shrink "
                         "(dangerous — this guard exists because of the 2026-07-27 "
                         "50KB-to-245-line truncation incident; use only if you mean it)")
    ap.add_argument("--session-key", default="", help="worker mode: session key to resume conversation")
    ap.add_argument("--worker-sessions", action="store_true", help="list all worker sessions and exit")
    ap.add_argument("--worker-sessions-clear", nargs="?", const="__ALL__", default=None,
                    help="clear worker sessions (bare flag clears all, or specify a key to clear one)")
    ap.add_argument("--note", help="send a note to the specified project inbox")
    ap.add_argument("--inbox", action="store_true", help="list unread notes in the current project inbox")
    ap.add_argument("--peek", action="store_true", help="peek at the inbox (show count/subjects, don't mark read)")
    ap.add_argument("--subject", default="", help="subject for the note")
    ap.add_argument("--answers", default="", help="optional request id(s) this note answers (comma-separated)")
    ap.add_argument("--priority", default="normal", help="priority for the note (low|normal|high)")
    ap.add_argument("--agent", action="store_true", help="agent mode: use agy or codewhale exec for multi-step exploration")
    ap.add_argument("--runner", default="agy", help="agent mode runner: agy (default) or codewhale")
    ap.add_argument("--timeout", type=int, default=600, help="agent mode: timeout in seconds (default 600, max 1800)")
    ap.add_argument("--route-task", help="path to a note file to execute via route_task")
    ap.add_argument("--send-to-owner", action="store_true", help="send files to owner's telegram")
    ap.add_argument("--file", action="append", default=[], help="file to send to owner (repeatable, absolute path)")
    ap.add_argument("--title", default="", help="title (caption) for the file being sent")
    ap.add_argument("--dashboard", choices=["inbox", "tasks", "both"], default=None,
                    help="push the given pinned Telegram dashboard(s) (edits in place)")
    ap.add_argument("--dashboard-dry-run", choices=["inbox", "tasks", "both"], default=None,
                    help="render the given dashboard(s) to stdout — no Telegram API call")
    # D-233: a reviewer's verdict is the only signal that measures code QUALITY —
    # verify_status, attempts and self-fix rounds say a run finished, not that its
    # output was any good. The layer-2 reviewer records one after every delegation.
    ap.add_argument("--score", action="store_true",
                    help="record a reviewer verdict for a delegated run (needs --model, --quality)")
    ap.add_argument("--quality", type=int, default=None, help="--score: reviewer quality, 1-5")
    ap.add_argument("--score-note", default="", help="--score: one-line justification")
    ap.add_argument("--task", default="", help="--score: the T-id this verdict belongs to")
    ap.add_argument("--scorecard", action="store_true",
                    help="per-model comparison over the ledger (outcome, tokens, latency, real $, equiv $, quality)")
    # T-1000: quota preflight — probe every worker_ladder channel before spending.
    ap.add_argument("--quota", action="store_true",
                    help="probe each delegation_policy.json worker_ladder channel's "
                         "quota (ok/exhausted/unreachable/unknown) plus router-side "
                         "headroom; exit 0 if any rung is ok, 3 if all are unusable")
    ap.add_argument("--json", action="store_true",
                    help="--quota: print one machine-readable JSON object instead of "
                         "human-readable lines")
    ap.add_argument("--fresh", action="store_true",
                    help="--quota: bypass the quota_probe.json cache and re-probe now")
    a = ap.parse_args()

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING if a.quiet else logging.DEBUG)

    if a.audit:
        show_audit()
        return
    if a.cost:
        since = dt.datetime.now().astimezone().isoformat()[:10] if a.today else a.since
        show_cost(since=since, by=a.by)
        return
    if a.score:
        if os.environ.get("AI_ROUTER_IN_WORKER"):
            sys.exit("❌ --score refused: this process is running inside a delegated worker "
                      "session (AI_ROUTER_IN_WORKER is set) — a worker may not grade its own "
                      "output. Run --score from the reviewing session instead.")
        if not a.model or a.quality is None:
            sys.exit("❌ --score needs --model and --quality (1-5)")
        import scorecard
        try:
            rec = scorecard.record_review_score(AUDIT, a.model, a.quality, a.score_note, a.task)
        except ValueError as e:
            sys.exit(f"❌ {e}")
        print(f"✅ scored {rec['model_asked']} {rec['quality']}/5"
              + (f" for {rec['task']}" if rec.get("task") else ""))
        return
    if a.calibrate_quota:
        if not a.channel or a.pct_before is None or a.pct_after is None or not a.since:
            sys.exit("❌ --calibrate-quota requires --channel, --pct-before, --pct-after, and --since")
        delta = abs(a.pct_after - a.pct_before)
        if delta < 2.0:
            sys.exit(f"❌ Refusing calibration: delta {delta:.2f}% is < 2 points (too noisy)")

        since_dt = _ts_local(a.since)
        if not since_dt:
            sys.exit("❌ Invalid --since timestamp")

        non_cached_spent = 0
        if AUDIT.exists():
            with AUDIT.open("r") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        ts = _ts_local(rec.get("ts", ""))
                        if ts and ts >= since_dt and rec.get("quota_channel") == a.channel and not rec.get("cached"):
                            c_in = rec.get("in") or 0
                            c_out = rec.get("out") or 0
                            c_cache = rec.get("cache") or 0
                            if a.channel.startswith("google-ai-pro"):
                                non_cached_in = c_in
                            else:
                                non_cached_in = max(0, c_in - c_cache)
                            non_cached_spent += non_cached_in + c_out
                    except Exception:  # noqa: BLE001, S112
                        pass

        if non_cached_spent == 0:
            sys.exit("❌ No tokens spent in the given window")

        weekly_tokens = int(non_cached_spent / (delta / 100.0))
        print(f"Calibration: {non_cached_spent} tokens / {delta:.2f}% = {weekly_tokens:,} weekly tokens")

        budgets = {}
        if BUDGETS.exists():
            try:
                budgets = json.loads(BUDGETS.read_text())
            except Exception:  # noqa: BLE001, S112
                pass

        today_str = dt.datetime.now().astimezone().strftime("%Y-%m-%d")
        budgets.setdefault("weekly_token_quota", {})[a.channel] = {
            "tokens": weekly_tokens,
            "calibrated_at": today_str,
            "evidence": f"Calibrated from {non_cached_spent} tokens over {delta:.2f}% delta since {a.since}",
        }

        BUDGETS.parent.mkdir(parents=True, exist_ok=True)
        BUDGETS.write_text(json.dumps(budgets, indent=2) + "\n")
        sys.exit(0)

    if a.scorecard:
        import scorecard
        since = dt.datetime.now().astimezone().isoformat()[:10] if a.today else a.since
        print(scorecard.show_scorecard(AUDIT, since=since))
        return
    if a.quota:
        show_quota(fresh=a.fresh, as_json=a.json)
        return
    if a.cache_prune:
        before, after = cache_prune()
        if before == -1:
            sys.exit("❌ Cache prune failed (DB error/missing)")
        print(f"🧹 Cache prune: {before} -> {after} rows (-{before - after})")
        return
    if a.new and a.session:
        f = SESSIONS / f"{a.session}.json"
        f.exists() and f.unlink()
        print(f"↺ session '{a.session}' reset")
        if not (a.prompt or a.plan):
            return

    if a.channels or a.enable or a.disable:
        cmd_channels(enable_channel=a.enable, disable_channel=a.disable)
        return

    if a.worker_sessions:
        sessions = _load_worker_sessions()
        if not sessions:
            print("No worker sessions found.")
        else:
            print(f"{'SESSION KEY':<25} | {'CONVERSATION ID':<36} | AGE")
            print("-" * 80)
            now = time.time()
            for key, data in sorted(sessions.items()):
                conv_id = data.get("conversation_id", "")
                age_s = now - data.get("ts", 0)
                if age_s < 120:
                    age_str = f"{int(age_s)}s"
                elif age_s < 7200:
                    age_str = f"{int(age_s/60)}m"
                else:
                    age_str = f"{int(age_s/3600)}h"
                print(f"{key:<25} | {conv_id:<36} | {age_str}")
        return

    if a.worker_sessions_clear is not None:
        key_to_clear = None if a.worker_sessions_clear == "__ALL__" else a.worker_sessions_clear
        _clear_worker_session(key_to_clear)
        if key_to_clear:
            print(f"↺ cleared worker session '{key_to_clear}'")
        else:
            print("↺ cleared all worker sessions")
        return

    if a.inbox:
        try:
            curr_proj, _ = project_info()
            notes = list_notes(curr_proj, unread_only=True, peek=a.peek)
            if a.peek:
                if notes:
                    print(f"📬 {len(notes)} unread notes from manager")
                    for _, meta, _ in notes:
                        if meta.get("subject"):
                            print(f"  - {meta['subject']}")
                # If peek and 0 notes, print nothing as specified
            else:
                if not notes:
                    print("inbox is empty.")
                for i, (f, meta, body) in enumerate(notes, 1):
                    subj = f" - {meta.get('subject')}" if meta.get("subject") else ""
                    print(f"[{i}/{len(notes)}] note from {meta.get('from', 'unknown')} ({meta.get('created', '')}){subj}")
                    print(body.strip())
                    print("-" * 40)
        except Exception as e:  # noqa: BLE001
            sys.exit(f"❌ {e}")
        return

    if a.note:
        load_env()
        if not a.prompt:
            sys.exit("❌ need -p PROMPT or message string for the note body")
        try:
            print(send_note(a.note, a.prompt, priority=a.priority, subject=a.subject, answers=a.answers))
        except Exception as e:  # noqa: BLE001
            sys.exit(f"❌ {e}")
        return

    if a.route_task:
        try:
            task_note = parse_task_note_file(Path(a.route_task))
            print(route_task(task_note, verify_cmd=a.verify))
        except Exception as e:  # noqa: BLE001
            sys.exit(f"❌ {e}")
        return

    if a.send_to_owner:
        load_env()
        try:
            print(send_to_owner(a.file, a.title))
        except Exception as e:  # noqa: BLE001
            sys.exit(f"❌ {e}")
        return

    if a.dashboard_dry_run:
        import dashboards  # lazy: see circular-import note
        kinds = ["inbox", "tasks"] if a.dashboard_dry_run == "both" else [a.dashboard_dry_run]
        for k in kinds:
            text = dashboards.render_inbox() if k == "inbox" else dashboards.render_tasks()
            print(f"===== {k} =====")
            print(text)
        return

    if a.dashboard:
        load_env()
        import dashboards  # lazy
        kinds = ["inbox", "tasks"] if a.dashboard == "both" else [a.dashboard]
        try:
            for k in kinds:
                print(f"{k}: {dashboards.push_dashboard(k)}")
        except Exception as e:  # noqa: BLE001
            sys.exit(f"❌ {e}")
        return


    load_env()
    prompt = Path(a.plan).read_text() if a.plan else a.prompt
    if not prompt:
        sys.exit("❌ need -p PROMPT or --plan FILE (or --audit / --new / --channels)")

    if a.agent:
        timeout = min(max(a.timeout, 1), 1800)
        # Raw a.model (None when unset): each runner has its own default, and
        # a resolved chat default like "minimax" is meaningless to agy.
        try:
            print(agent_delegate(prompt, runner=a.runner, model=a.model, workdir=Path.cwd(), verify_cmd=a.verify, estimate=a.estimate, timeout_s=timeout, no_verify_reason=a.no_verify_reason))
        except ValueError as e:
            sys.exit(f"❌ {e}")
        return

    if a.files:
        try:
            model = resolve_model(a.model or router_default("worker"))
        except ValueError as e:
            sys.exit(f"❌ {e}")
        print(worker_delegate(prompt, model, a.files, a.allow_write, a.verify, a.retries,
                              estimate=a.estimate, allow_full_rewrite=a.allow_full_rewrite,
                              session_key=a.session_key or None, self_fix=not a.no_self_fix,
                              no_verify_reason=a.no_verify_reason, max_files=a.max_files,
                              max_input_bytes=a.max_input_bytes,
                              max_tokens_per_run=a.max_tokens_per_run,
                              unlimited_tokens_reason=a.unlimited_tokens_reason))
        return

    try:
        model = resolve_model(a.model or "minimax")
    except ValueError as e:
        sys.exit(f"❌ {e}")

    use_cache = not a.no_cache
    answer = delegate(prompt, model, a.session, a.system, use_cache=use_cache, estimate=a.estimate,
                       web_search=not a.no_search, max_tool_calls=a.max_tool_calls)

    if a.out:
        Path(a.out).write_text(answer)
        print(f"answer written → {a.out} ({len(answer)} chars)")
    else:
        print(answer)


if __name__ == "__main__":
    main()
