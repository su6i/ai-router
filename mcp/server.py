#!/usr/bin/env python3
"""mcp/server.py — hand-rolled stdio JSON-RPC MCP server exposing capped
delegate.py tools (WO6, MCP-SERVER-DESIGN.md).

Wire format verified against the official Model Context Protocol
specification, revision 2025-11-25
(https://modelcontextprotocol.io/specification/2025-11-25) — the latest
ratified spec as of 2026-07-03 (a 2026-07-28 release candidate exists but is
not yet final). Three methods only: initialize, tools/list, tools/call, plus
the notifications/initialized notification, newline-delimited JSON-RPC 2.0
over stdio. Stdlib-only per design Decision 1 (hand-rolled over the `mcp`
SDK — no new dependency).

Golden rule: cheap-model output must never flood the caller's context.
delegate_worker returns only the existing <=25-line summary contract (file
contents never cross the wire); delegate_research is capped by
max_output_tokens (request parameter, low default). No uncapped chat tool,
ever — see "Non-goals" in the design doc.
"""  # noqa: EXE001
import contextlib
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _db_dep_importable() -> bool:
    """True if the running interpreter can import the project's DB dependency
    (psycopg). Cheap: only imports a module already on sys.path or site-packages,
    never opens a connection."""
    try:
        import psycopg  # noqa: F401
        return True
    except ImportError:
        return False


def _venv_python() -> Path:
    """Path to this repo's own venv interpreter, which has project deps."""
    return Path(__file__).resolve().parent.parent / ".venv" / "bin" / "python"


def _maybe_reexec_into_venv() -> None:
    """If the running interpreter cannot import psycopg, re-exec this same
    process through <repo>/.venv/bin/python -- so the server (and the gate
    hook, which imports this same pattern) work correctly regardless of how
    the caller happens to spell "python3" in its launch config. Guarded by an
    env marker so this can fire AT MOST ONCE ever (never a re-exec loop, even
    if the venv interpreter is somehow ALSO missing the dependency)."""
    if os.environ.get("AI_ROUTER_MCP_REEXEC_DONE") == "1":
        return
    if _db_dep_importable():
        return
    venv_python = _venv_python()
    if not venv_python.exists():
        return
    if Path(sys.executable).resolve() == venv_python.resolve():
        return
    os.environ["AI_ROUTER_MCP_REEXEC_DONE"] = "1"
    os.execv(str(venv_python), [str(venv_python), *sys.argv])


_maybe_reexec_into_venv()

import delegate as d  # noqa: E402


# --- Stale-code detection (T-950) ----------------------------------------
# This server process holds these modules in memory as of the moment it was
# spawned. If a file changes on disk afterward (e.g. mid-session edit), the
# running process keeps executing the OLD code with no visible sign to the
# caller -- a tool result can report a confident "verified" against code that
# no longer exists on disk. Detected cheaply (mtime+size stat only, no
# hashing, no filesystem watcher) and surfaced loudly in the tool result
# rather than attempting an unsafe runtime hot-reload.
_WATCHED_SRC_MODULES = ["delegate", "sessions_index", "skills_index",
                        "rules_index", "code_index", "dashboards"]
_SRC_DIR = Path(__file__).resolve().parent.parent / "src"


def _fingerprint_sources() -> dict:
    """Return {absolute file path: (mtime_ns, size)} for each watched module
    file that currently exists on disk."""
    fingerprint = {}
    for _name in _WATCHED_SRC_MODULES:
        _path = _SRC_DIR / f"{_name}.py"
        try:
            _st = _path.stat()
        except OSError:
            continue
        fingerprint[str(_path)] = (_st.st_mtime_ns, _st.st_size)
    return fingerprint


_STARTUP_FINGERPRINT = _fingerprint_sources()


def _stale_source_files() -> list:
    """Return sorted basenames of watched files whose mtime or size differs
    from what was recorded at server startup."""
    _current = _fingerprint_sources()
    _changed = []
    for _path, _started in _STARTUP_FINGERPRINT.items():
        if _current.get(_path) != _started:
            _changed.append(Path(_path).name)
    return sorted(_changed)


STALE_CODE_WARNING_TEMPLATE = (
    "\n\n⚠️ STALE CODE WARNING: {files} changed on disk after this MCP server "
    "process started. This tool call ran against the OLD in-memory code, NOT "
    "what is on disk now -- do not treat this result as a verification of "
    "current code. There is no `claude mcp restart` command. Reconnect the "
    "server from the /mcp menu, or start a fresh Claude session, then retry."
)


PROTOCOL_VERSION = "2025-11-25"
SERVER_NAME = "ai-router-mcp"
SERVER_VERSION = "0.1.0"

# JSON-RPC error codes (spec-reserved ranges).
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
PARSE_ERROR = -32700
SERVER_ERROR = -32000  # implementation-defined: the delegate call itself failed

TOOLS = [
    {
        "name": "delegate_research",
        "description": (f"Ask a fact-lookup or live-data question with real web search. "
                         f"DEFAULT is read live from router_defaults.json (currently "
                         f"{d.router_default('research')}): the NEWEST Gemini flash the agy "
                         f"channel serves (Google AI Pro subscription), resolved live "
                         f"from `agy models`, never pinned to a generation, using its "
                         f"own grounded web-search tool: $0. "
                         f"grok stays reachable but is PAID and must "
                         f"be named explicitly — it routes via xAI's /v1/responses "
                         f"server-side web_search at ~$0.005/search, 3-6 searches per "
                         f"question, so ~$0.02-$0.05 a call. USE THIS INSTEAD of "
                         f"WebSearch/WebFetch or answering from memory whenever the "
                         f"question is: a current fact, a version/license/API check, or "
                         f"doc verification. Never for bulk chat."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "model": {"type": "string",
                          "enum": [
                              "gemini-hydrogen-low", "gemini-hydrogen-medium", "gemini-hydrogen-high",
                              "gemini-helium-medium", "gemini-helium-high",
                              "gemini-carbon", "gemini-neon",
                              "gemini-flash", "agy", "grok", "grok-4.5",
                          ],
                          "description": f"router alias; default is read live from router_defaults.json "
                                         f"(currently {d.router_default('research')}, $0 via agy) "
                                         f"or PAID grok (4.3) / grok-4.5"},
                "max_output_tokens": {"type": "integer", "default": 500, "maximum": 2000,
                                      "description": "grok only; agy is not token-capped"},
                "search": {"type": "boolean", "default": True,
                           "description": "enable live web search (true = live data). "
                                          "grok: server-side web_search, ~$0.005/call. "
                                          "agy: its own grounded search tool, $0"},
                "max_tool_calls": {"type": "integer", "default": 6, "maximum": 20,
                                   "description": "grok only — cap server-side "
                                                  "web_search calls per request; an "
                                                  "uncapped live question once made 15 "
                                                  "calls and cost $0.389"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "delegate_worker",
        "description": ("Delegate grunt coding to a cheap model that reads and writes "
                         "the files on disk ITSELF — file contents never enter your "
                         "context; only a <=25-line summary comes back. USE THIS "
                         "INSTEAD OF Edit/Write whenever the task is: new "
                         "implementation over ~40 lines, test files, boilerplate, or "
                         "the same mechanical change across 2+ files. Golden rule: "
                         "call it BEFORE reading the target files — pass paths, not "
                         "contents. Model ladder: default model is read live from "
                         f"router_defaults.json (currently {d.router_default('worker')}) "
                         "-> flash/pro/minimax (PAID, explicit only) when default fails "
                         "verify. No automatic fallback between them — a paid "
                         "model must be named explicitly. Always "
                         "pass verify (e.g. 'uv run pytest -q') when the repo has "
                         "tests. Large existing files (>=12KB) are patched via the "
                         "router's PATCH protocol, never fully rewritten — a full "
                         "rewrite of a large file is rejected automatically. Claude "
                         "models are never reachable here."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "files": {"type": "string",
                          "description": "comma-separated, as --files"},
                "allow_write": {"type": "string",
                                "description": "globs, as --allow-write"},
                "verify": {"type": "string", "default": ""},
                "model": {"type": "string",
                          "description": f"router alias; default is read live from router_defaults.json (currently {d.router_default('worker')})"},
                "retries": {"type": "integer", "default": 1, "maximum": 2},
                "workdir": {"type": "string",
                            "description": "absolute path of the repo the files live in"},
                "no_verify_reason": {"type": "string",
                                     "description": "escape hatch: explicit reason to skip --verify on a docs/text-only run; empty/whitespace is rejected"},
                "max_files": {"type": "integer",
                              "description": "override the default 8-file-per-run cap for this call"},
                "max_tokens_per_run": {"type": "integer",
                                       "description": "override the default 8,000,000-token-per-run circuit breaker for this call; 0 disables it (agy channel only) and requires a non-empty unlimited_tokens_reason"},
                "unlimited_tokens_reason": {"type": "string",
                                            "description": "required when max_tokens_per_run=0: explicit, logged reason for disabling the per-run token circuit breaker; empty/whitespace is rejected"},
            },
            "required": ["prompt", "workdir"],
        },
    },
    {
        "name": "delegate_agent",
        "description": "USE for multi-step grunt tasks needing exploration (find+fix across unknown files, iterative debugging); prefer delegate_worker when the file list is already known.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "workdir": {"type": "string", "description": "absolute path"},
                "model": {"type": "string"},
                "runner": {"type": "string", "default": "agy"},
                "verify": {"type": "string", "default": ""},
                "timeout": {"type": "integer", "default": 600, "maximum": 1800},
                "no_verify_reason": {"type": "string",
                                     "description": "escape hatch: explicit reason to skip --verify; empty/whitespace is rejected"},
            },
            "required": ["prompt", "workdir"],
        },
    },
    {
        "name": "rules_lookup",
        "description": ("Retrieve only the most relevant rule/doc chunks "
                         "(constitution rules, project docs, skills) for a query — "
                         "USE THIS instead of reading whole rule files; "
                         "output is capped at ~2k tokens. If 'repo' is omitted, it is "
                         "inferred from the current working directory."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "default": 5},
                "collection": {"type": "string", "default": "rules", "enum": ["rules", "skills", "sessions"]},
                "repo": {"type": "string", "default": "",
                         "description": "Explicit repo to search. If omitted, inferred from CWD."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "code_lookup",
        "description": ("Retrieve only the most relevant code chunks (functions/classes) "
                         "for a query — USE THIS instead of exploratory file reads; "
                         "output is capped at ~2k tokens. If 'repo' is omitted, it is "
                         "inferred from the current working directory. 'path_prefix' is "
                         "a path filter within that repo."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "default": 5},
                "graph": {"type": "boolean", "default": False},
                "path_prefix": {"type": "string", "default": "",
                                "description": "Path-prefix filter within the searched repo, e.g. 'src/'. NOT a repo selector."},
                "repo": {"type": "string", "default": "",
                         "description": "Explicit repo to search. If omitted, inferred from CWD."},
                "all_repos": {"type": "boolean", "default": False,
                              "description": "Search every configured repo instead of just one; each result is prefixed with its repo name."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "rag_status",
        "description": ("Return per-collection RAG freshness/health counts and timestamps "
                         "alongside this MCP server's version and running Python interpreter "
                         "path, so a single call answers both store health and process health."),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "send_note",
        "description": "Send a note to another agent's inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to_project": {"type": "string", "description": "The target project to send the note to."},
                "message": {"type": "string", "description": "The content of the note."},
                "priority": {"type": "string", "enum": ["low", "normal", "high"], "default": "normal"},
                "subject": {"type": "string"},
                "answers": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}}
                    ],
                    "description": "Optional request ID(s) this note answers (e.g. 'ARX-REQ-009' or ['ARX-REQ-009', 'ARX-REQ-010'])."
                }
            },
            "required": ["to_project", "message"]
        }
    },
    {
        "name": "list_notes",
        "description": "List unread notes for a project, marking them as read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "The explicit target project."},
                "unread_only": {"type": "boolean", "default": True}
            },
            "required": ["project"]
        }
    },
    {
        "name": "route_task",
        "description": "Execute a task-note with push/merge refusal and a $0-first executor ladder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_note": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string"},
                        "goal": {"type": "string"},
                        "constraints": {"type": "string", "default": ""},
                        "priority": {"type": "string", "default": "normal"},
                        "from_project": {"type": "string"}
                    },
                    "required": ["repo", "goal"]
                },
                "verify": {"type": "string", "default": ""}
            },
            "required": ["task_note"]
        }
    },
    {
        "name": "send_to_owner",
        "description": "Send one or more files to the owner's Telegram as a document attachment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of absolute file paths to send."
                },
                "title": {
                    "type": "string",
                    "description": "Short title or caption for the files."
                },
                "bot": {
                    "type": "string",
                    "enum": ["ai-router", "su6i-yar"],
                    "default": "ai-router",
                    "description": "Telegram bot to send from ('ai-router' uses AI_ROUTER_BOT_TOKEN, 'su6i-yar' uses SU6I_YAR_BOT_TOKEN)."
                }
            },
            "required": ["files", "title"]
        }
    },
    {
        "name": "dashboard_push",
        "description": ("Push/refresh the two pinned Telegram dashboards (inbox-notes "
                         "digest and open-tasks digest) — edits the existing pinned "
                         "messages in place rather than sending new ones. Returns only "
                         "a short status line, never the dashboard body."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["inbox", "tasks", "both"], "default": "both"},
            },
        },
    },
]



def _text_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _server_trailer() -> str:
    """Short version/interpreter trailer appended to RAG tool results (D5)."""
    return f"\n\n[{SERVER_NAME} v{SERVER_VERSION} · python={sys.executable}]"


def _with_server_trailer(result: dict) -> dict:
    """Append the version/interpreter trailer to text blocks in a tool result."""
    trailer = _server_trailer()
    for block in result.get("content", []):
        if block.get("type") == "text":
            block["text"] = block["text"] + trailer
    return result


def _rpc_result(id_, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _rpc_error(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": _redact(message)}}


def _redact(text: str) -> str:
    """Scrub secrets from any text that leaves the server over the wire."""
    return d._redact(text)





def handle_delegate_research(args: dict) -> dict:
    question = args.get("question")
    if not question or not isinstance(question, str):
        raise ValueError("'question' is required and must be a non-empty string")
    max_output_tokens = args.get("max_output_tokens", 500)
    if not isinstance(max_output_tokens, int) or isinstance(max_output_tokens, bool) \
            or not (0 < max_output_tokens <= 2000):
        raise ValueError("'max_output_tokens' must be an integer in (0, 2000]")
    search = args.get("search", True)
    if not isinstance(search, bool):
        raise ValueError("'search' must be a boolean")
    max_tool_calls = args.get("max_tool_calls", d.XAI_MAX_TOOL_CALLS)
    if not isinstance(max_tool_calls, int) or isinstance(max_tool_calls, bool) \
            or not (0 < max_tool_calls <= 20):
        raise ValueError("'max_tool_calls' must be an integer in (0, 20]")
    model = d.resolve_model(args.get("model") or d.router_default("research"))

    if d.MODELS[model]["provider"] == "agy_cli":
        # agy searches the web only when it is allowed to use its own tools, so
        # research CANNOT go through delegate()/worker_delegate — that path sends
        # AGY_NO_TOOLS_ADDENDUM and would silently answer from memory, which is the
        # exact failure this tool exists to prevent. Route it through the agent
        # path instead, which leaves the tools on. The workdir is a throwaway
        # scratch dir with no repo in it: agent mode CAN write, and research must
        # never touch a real checkout.
        scratch = d.DATA_DIR / "research-scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        task = (
            f"{question}\n\n"
            "---\n"
            "Answer using your web search tool — do NOT answer from memory. Cite a "
            "source URL for every factual claim. If a claim has no source, mark it "
            "explicitly as an estimate. If you could not search, say so plainly "
            "instead of guessing. Answer only; do not create, modify or delete any "
            "file, and do not run git."
            if search else
            f"{question}\n\n---\nAnswer directly. Do not create, modify or delete any "
            "file, and do not run git."
        )
        with contextlib.redirect_stdout(io.StringIO()):
            envelope = d.agent_delegate(
                task,
                runner="agy",
                model=model,
                workdir=scratch,
                via="mcp",
                no_verify_reason="research mode: read-only by construction, no files declared",
                is_research=True,
            )
        # agent_delegate returns a run-status envelope and parks the model's actual
        # text in a log file. A research caller wants the ANSWER, so unwrap it —
        # falling back to the envelope if the log is unreadable, never returning a
        # bare "COMPLETED" that reads like an answer but contains nothing.
        answer = envelope
        for line in envelope.splitlines():
            if line.startswith("output saved"):
                log_path = Path(line.split(":", 1)[1].strip())
                try:
                    text = log_path.read_text(errors="ignore").strip()
                    if text:
                        answer = text
                except OSError:
                    pass
                break
        return _text_result(f"{answer}\n\ncost: $0.000000 (agy — subscription quota)")

    with contextlib.redirect_stdout(io.StringIO()):
        answer = d.delegate(question, model, max_output_tokens=max_output_tokens, via="mcp",
                             web_search=search, max_tool_calls=max_tool_calls)
    cost = d.get_last_cost()
    return _text_result(f"{answer}\n\ncost: ${cost:.6f}")


def handle_delegate_worker(args: dict) -> dict:
    prompt = args.get("prompt")
    if not prompt or not isinstance(prompt, str):
        raise ValueError("'prompt' is required and must be a non-empty string")
    workdir = args.get("workdir")
    if not workdir or not isinstance(workdir, str) or not Path(workdir).is_absolute():
        raise ValueError("'workdir' is required and must be an absolute path")
    retries = args.get("retries", 1)
    if not isinstance(retries, int) or isinstance(retries, bool) or not (0 <= retries <= 2):
        raise ValueError("'retries' must be an integer in [0, 2]")
    model = d.resolve_model(args.get("model") or d.router_default("worker"))

    with contextlib.redirect_stdout(io.StringIO()):
        summary = d.worker_delegate(
            prompt, model, args.get("files", ""), args.get("allow_write", ""),
            args.get("verify", ""), retries, project_root=Path(workdir), via="mcp",
            no_verify_reason=args.get("no_verify_reason"), max_files=args.get("max_files"),
            max_tokens_per_run=args.get("max_tokens_per_run"),
            unlimited_tokens_reason=args.get("unlimited_tokens_reason"))
    return _text_result(summary)


def handle_delegate_agent(args: dict) -> dict:
    prompt = args.get("prompt")
    if not prompt or not isinstance(prompt, str):
        raise ValueError("'prompt' is required and must be a non-empty string")
    workdir = args.get("workdir")
    if not workdir or not isinstance(workdir, str) or not Path(workdir).is_absolute():
        raise ValueError("'workdir' is required and must be an absolute path")
    timeout = args.get("timeout", 600)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not (0 < timeout <= 1800):
        raise ValueError("'timeout' must be an integer in (0, 1800]")
    
    runner = args.get("runner", "agy")
    model = args.get("model")
    verify = args.get("verify", "")

    with contextlib.redirect_stdout(io.StringIO()):
        summary = d.agent_delegate(
            prompt, runner=runner, model=model, workdir=workdir, verify_cmd=verify,
            via="mcp", timeout_s=timeout, no_verify_reason=args.get("no_verify_reason"))
    return _text_result(summary)

def handle_rules_lookup(args: dict) -> dict:
    query = args.get("query")
    if not query or not isinstance(query, str):
        raise ValueError("'query' is required and must be a non-empty string")
    k = args.get("k", 5)
    if not isinstance(k, int) or isinstance(k, bool) or not (0 < k <= 20):
        raise ValueError("'k' must be an integer in (0, 20]")
    collection = args.get("collection", "rules")
    if collection not in ("rules", "skills", "sessions"):
        raise ValueError("'collection' must be 'rules', 'skills', or 'sessions'")

    # src/ is already on sys.path (top of this file) — importing as
    # "rules_index" keeps delegate a single module identity in this process.
    if collection == "sessions":
        import sessions_index as index_mod
    elif collection == "skills":
        import skills_index as index_mod
    else:
        import rules_index as index_mod

    class Args:
        pass
    a = Args()
    a.query = query
    a.k = k
    a.repo = args.get("repo") or None

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        index_mod.cmd_search(a)
    return _with_server_trailer(_text_result(out.getvalue()))


def handle_code_lookup(args: dict) -> dict:
    query = args.get("query")
    if not query or not isinstance(query, str):
        raise ValueError("'query' is required and must be a non-empty string")
    k = args.get("k", 5)
    if not isinstance(k, int) or isinstance(k, bool) or not (0 < k <= 20):
        raise ValueError("'k' must be an integer in (0, 20]")

    import code_index as ci

    path_prefix = args.get("path_prefix", "")
    class Args:
        pass
    a = Args()
    a.query = query
    a.k = k
    a.graph = bool(args.get("graph"))
    a.repo = path_prefix
    a.all_repos = bool(args.get("all_repos"))

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        ci.cmd_search(a, repo=args.get("repo") or None)
    text = out.getvalue()
    if path_prefix and not text.strip():
        try:
            indexed = ci.list_indexed_repos()
        except Exception:  # noqa: BLE001 — diagnostic fallback only
            indexed = []
        repos_str = ", ".join(indexed) if indexed else "(none)"
        text = (
            f"No matches: path_prefix {path_prefix!r} matches no indexed repo; "
            f"indexed repos are: {repos_str}"
        )
    return _with_server_trailer(_text_result(text))


def handle_rag_status(args: dict) -> dict:
    import rag_ingest

    freshness = rag_ingest.rag_freshness()
    payload = {
        "server_name": SERVER_NAME,
        "server_version": SERVER_VERSION,
        "interpreter": sys.executable,
        "collections": freshness,
    }
    return _with_server_trailer(_text_result(json.dumps(payload, indent=2)))



def handle_send_note(args: dict) -> dict:
    to_project = args.get("to_project")
    if not to_project or not isinstance(to_project, str):
        raise ValueError("'to_project' is required and must be a non-empty string")
    message = args.get("message")
    if not message or not isinstance(message, str):
        raise ValueError("'message' is required and must be a non-empty string")
    priority = args.get("priority", "normal")
    subject = args.get("subject", "")
    answers = args.get("answers")
    
    res = d.send_note(to_project, message, priority=priority, subject=subject, answers=answers)
    return _text_result(res)

def handle_list_notes(args: dict) -> dict:
    project = args.get("project")
    if not project or not isinstance(project, str):
        raise ValueError("'project' is required and must be a non-empty string")
    unread_only = args.get("unread_only", True)
    
    notes = d.list_notes(project, unread_only=unread_only)
    if not notes:
        return _text_result("No unread notes.")
    
    lines = []
    for f, meta, body in notes:
        subj = f" - {meta.get('subject')}" if meta.get("subject") else ""
        lines.append(f"From {meta.get('from', 'unknown')} ({meta.get('created', '')}){subj}\n{body.strip()}")
    
    return _text_result("\n---\n".join(lines))


def handle_route_task(args: dict) -> dict:
    task_note = args.get("task_note")
    if not task_note or not isinstance(task_note, dict):
        raise ValueError("'task_note' is required and must be an object")
        
    verify_cmd = args.get("verify", "")
    
    with contextlib.redirect_stdout(io.StringIO()):
        report = d.route_task(task_note, verify_cmd=verify_cmd)
        
    return _text_result(report)


def handle_send_to_owner(args: dict) -> dict:
    files = args.get("files")
    if not files or not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        raise ValueError("'files' is required and must be a non-empty list of strings")
    title = args.get("title", "")
    bot = args.get("bot", "ai-router")
    if not isinstance(bot, str):
        raise ValueError("'bot' must be a string (valid choices: ai-router, su6i-yar)")
    
    try:
        res = d.send_to_owner(files, title, bot=bot)
    except Exception as e:
        raise ValueError(str(e)) from e
        
    return _text_result(res)


def handle_dashboard_push(args: dict) -> dict:
    kind = args.get("kind", "both")
    if kind not in ("inbox", "tasks", "both"):
        raise ValueError("'kind' must be one of: inbox, tasks, both")
    import dashboards  # lazy: dashboards.py imports delegate at module level, avoid a cycle
    kinds = ["inbox", "tasks"] if kind == "both" else [kind]
    parts = []
    for k in kinds:
        parts.append(f"{k}: {dashboards.push_dashboard(k)}")
    return _text_result(" · ".join(parts))


TOOL_HANDLERS = {
    "delegate_research": handle_delegate_research,
    "delegate_worker": handle_delegate_worker,
    "delegate_agent": handle_delegate_agent,
    "rules_lookup": handle_rules_lookup,
    "code_lookup": handle_code_lookup,
    "rag_status": handle_rag_status,
    "send_note": handle_send_note,
    "list_notes": handle_list_notes,
    "route_task": handle_route_task,
    "send_to_owner": handle_send_to_owner,
    "dashboard_push": handle_dashboard_push,
}


def handle_tools_call(id_, params: dict):
    name = (params or {}).get("name")
    arguments = (params or {}).get("arguments") or {}
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return _rpc_error(id_, INVALID_PARAMS, f"Unknown tool: {name}")
    try:
        result = handler(arguments)
    except ValueError as e:
        return _rpc_error(id_, INVALID_PARAMS, str(e))
    except SystemExit as e:
        return _rpc_error(id_, SERVER_ERROR, str(e.code) if e.code else "delegate exited")
    except ModuleNotFoundError as e:
        return _rpc_error(id_, SERVER_ERROR,
            f"{type(e).__name__}: {e} -- running under interpreter {sys.executable}. "
            f"Fix: this interpreter is missing a project dependency. Launch this server "
            f"via {_venv_python()} instead of a bare 'python3', or run `uv sync` against "
            f"that venv.")
    except Exception as e:  # noqa: BLE001 — fail loud over the wire, never swallow
        return _rpc_error(id_, SERVER_ERROR, f"{type(e).__name__}: {e}")
    stale = _stale_source_files()
    if stale:
        warning = STALE_CODE_WARNING_TEMPLATE.format(files=", ".join(stale))
        for _block in result.get("content", []):
            if _block.get("type") == "text":
                _block["text"] = _block["text"] + warning
    return _rpc_result(id_, result)


def handle_request(msg: dict):
    """Returns a JSON-RPC response dict, or None for notifications (per spec,
    the server MUST NOT reply to a message with no 'id')."""
    method = msg.get("method")
    is_notification = "id" not in msg
    id_ = msg.get("id")

    if method == "tools/call":
        params = msg.get("params") or {}
        tool = params.get("name")
        args = params.get("arguments") or {}
        m = args.get("model")
        if not m:
            if tool == "delegate_research":
                m = d.router_default("research")
            elif tool == "delegate_worker":
                m = d.router_default("worker")
            elif tool == "delegate_agent":
                m = "None"
        print(f"[req {id_}] {method} {tool} model={m}", file=sys.stderr)
    elif method and not is_notification:
        print(f"[req {id_}] {method} - model=-", file=sys.stderr)

    if method == "initialize":
        return _rpc_result(id_, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return _rpc_result(id_, {"tools": TOOLS})
    if method == "tools/call":
        return handle_tools_call(id_, msg.get("params"))
    if is_notification:
        return None
    return _rpc_error(id_, METHOD_NOT_FOUND, f"Method not found: {method}")


def main():
    d.load_env()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(json.dumps(_rpc_error(None, PARSE_ERROR, "Parse error")), flush=True)
            continue
        resp = handle_request(msg)
        if resp is not None:
            print(json.dumps(resp), flush=True)


if __name__ == "__main__":
    main()
