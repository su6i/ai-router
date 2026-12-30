"""Tests for mcp/server.py — WO6, MCP-lite server exposing capped delegate
tools (delegate_research, delegate_worker) over stdio JSON-RPC.

Wire format verified against the Model Context Protocol specification
revision 2025-11-25 (see comment at the top of mcp/server.py).

No network calls, no real `agy` subprocess: the server subprocess is booted
through a tiny bootstrap script that monkeypatches delegate.call_gemini
(canned stub — kept in delegate.py for research-tool tests via a throwaway
"test-gemini" MODELS entry; the real
free-quota "gemini" entry but not the plumbing), delegate.call_agy_print
(canned stub for the new agy worker-backend default), and delegate.call_openai
(hard-fails if ever invoked) before running server.main(). This is required,
not optional: server.main() calls delegate.load_env(), which reloads real
provider keys from the shared vault
(~/.local/share/agent-projects/_shared/secrets/.env) regardless of what this
test's subprocess env sets or unsets — so any un-stubbed call path would be a
live, billable request. GEMINI_API_KEY is also set to a placeholder so
delegate.py's missing-key guard does not fire; AI_ROUTER_DATA_DIR points at a
tmp vault so the audit ledger/cache never touch the real vault.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
MCP_DIR = REPO_ROOT / "mcp"

BOOTSTRAP_TEMPLATE = """
import sys
sys.path.insert(0, {src!r})
sys.path.insert(0, {mcp_dir!r})
import delegate as d

# call_gemini()/provider=="gemini" is deliberately kept in delegate.py (owner
# decree 2026-07-27 removed the free-quota "gemini" MODELS entry, not the
# plumbing) -- register a throwaway MODELS entry so delegate_research tests
# can still exercise it via the canned fake below.
d.MODELS["test-gemini"] = {{
    "api": "test-gemini-model", "provider": "gemini",
    "url": "https://generativelanguage.googleapis.com/v1beta",
    "cin": 0.0, "cout": 0.0, "key": "GEMINI_API_KEY",
    "quota_channel": "test-free",
}}
d.ALIASES["test-gemini"] = "test-gemini"

_RESPONSES = {responses!r}
_calls = {{"n": 0}}

def _fake_call_gemini(spec, key, history, system, max_output_tokens=8192):
    text = _RESPONSES[min(_calls["n"], len(_RESPONSES) - 1)]
    _calls["n"] += 1
    if text == "__RAISE__":
        raise RuntimeError("stubbed provider failure")
    return (text.format(max_output_tokens=max_output_tokens), spec["api"],
            "resp-%d" % _calls["n"], 10, 5, 0, None)

def _fake_call_agy_print(prompt, model, root, to, conversation_id=None):
    text = _RESPONSES[min(_calls["n"], len(_RESPONSES) - 1)]
    _calls["n"] += 1
    if text == "__RAISE__":
        raise RuntimeError("stubbed provider failure")
    return (text, model, None, 0, 0, 0, None)

def _fake_call_openai(spec, key, history, system, max_output_tokens=8192):
    # Hard safety net: this test suite must make zero real provider calls.
    # load_env() (called by server.main()) reloads real keys from the shared
    # vault regardless of this subprocess's env, so any un-stubbed path here
    # would be a live, billable request.
    raise AssertionError("call_openai must never be invoked in tests")

d.call_gemini = _fake_call_gemini
d.call_agy_print = _fake_call_agy_print
d.call_openai = _fake_call_openai

def _fake_agent_delegate(*args, **kwargs):
    return "agent summary"
d.agent_delegate = _fake_agent_delegate

class FakeResponse:
    def __init__(self, json_data, status_code=200):
        self._json = json_data
        self.status_code = status_code
    def json(self):
        return self._json

def _fake_httpx_post(url, *args, **kwargs):
    if "sendMessage" in url:
        return FakeResponse({{"ok": True, "result": {{"message_id": 999}}}})
    if "pinChatMessage" in url:
        return FakeResponse({{"ok": True, "result": {{}}}})
    return FakeResponse({{"ok": False}})
import httpx
httpx.post = _fake_httpx_post

import server
server.main()
"""


def _spawn_server(tmp_path, responses, extra_env=None):
    bootstrap = tmp_path / "bootstrap.py"
    bootstrap.write_text(BOOTSTRAP_TEMPLATE.format(
        src=str(SRC_DIR), mcp_dir=str(MCP_DIR), responses=responses))
    env = dict(os.environ)
    env["AI_ROUTER_DATA_DIR"] = str(tmp_path / "vault")
    env["GEMINI_API_KEY"] = "fake-key-for-tests"
    # On machines without the vault (CI), load_env() finds no .env, so these
    # fakes are what keeps the server from failing the key check before it
    # reaches the code path under test. On dev machines the vault overrides.
    env["DEEPSEEK_API_KEY"] = "fake-key-for-tests"
    env["MINIMAX_API_KEY"] = "fake-key-for-tests"
    env["AI_ROUTER_BOT_TOKEN"] = "fake-bot-token"
    env["TELEGRAM_OWNER_CHAT_ID"] = "fake-chat-id"
    env.pop("GROK_API_KEY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.Popen(
        [sys.executable, str(bootstrap)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1, env=env)


def _send(proc, msg):
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()


def _recv(proc):
    line = proc.stdout.readline()
    assert line, f"no response from server (stderr: {proc.stderr.read()})"
    return json.loads(line)


def _init(proc):
    _send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                             "clientInfo": {"name": "test-client", "version": "0.0.1"}}})
    resp = _recv(proc)
    _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    return resp


@pytest.fixture
def server_proc(tmp_path):
    proc = _spawn_server(tmp_path, ["stub response"])
    yield proc
    proc.stdin.close()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def test_initialize_advertises_tools_capability(server_proc):
    resp = _init(server_proc)
    assert resp["id"] == 1
    assert "error" not in resp
    result = resp["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert "tools" in result["capabilities"]
    assert result["serverInfo"]["name"]


def test_tools_list_exposes_exactly_tools(server_proc):
    _init(server_proc)
    _send(server_proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    resp = _recv(server_proc)
    tools = resp["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == {"delegate_research", "delegate_worker", "delegate_agent", "rules_lookup", "code_lookup",
                      "rag_status", "send_note", "list_notes", "route_task", "send_to_owner", "dashboard_push"}

    research = next(t for t in tools if t["name"] == "delegate_research")
    assert set(research["inputSchema"]["properties"]) == {
        "question", "model", "max_output_tokens", "search", "max_tool_calls"}

    worker = next(t for t in tools if t["name"] == "delegate_worker")
    assert set(worker["inputSchema"]["properties"]) == {
        "prompt", "files", "allow_write", "verify", "model", "retries", "workdir",
        "no_verify_reason", "max_files", "max_tokens_per_run",
        "unlimited_tokens_reason"}


def test_tools_call_delegate_research_returns_capped_answer_with_cost(tmp_path):
    proc = _spawn_server(tmp_path, ["research answer (cap={max_output_tokens})"])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "delegate_research",
                                "arguments": {"question": "what is 2+2?",
                                              "model": "test-gemini",
                                              "max_output_tokens": 321}}})
        resp = _recv(proc)
        assert "error" not in resp
        text = resp["result"]["content"][0]["text"]
        assert "research answer (cap=321)" in text
        assert "cost:" in text
        assert resp["result"]["isError"] is False
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_tools_call_delegate_worker_writes_file_within_workdir(tmp_path):
    workdir = tmp_path / "project"
    workdir.mkdir()
    response = (
        "===FILE: src/foo.py===\n"
        "def foo():\n"
        "    return 1\n"
        "===END FILE===\n"
        "===SUMMARY===\n"
        "added foo()\n"
        "===END SUMMARY===\n"
    )
    proc = _spawn_server(tmp_path, [response])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                     "params": {"name": "delegate_worker",
                                "arguments": {"prompt": "add foo()",
                                              "files": "src/foo.py",
                                              "allow_write": "src/**",
                                              "verify": "true",
                                              "retries": 1,
                                              "workdir": str(workdir)}}})
        resp = _recv(proc)
        assert "error" not in resp
        text = resp["result"]["content"][0]["text"]
        assert len(text.splitlines()) <= 25
        assert (workdir / "src" / "foo.py").read_text() == "def foo():\n    return 1\n"
        assert not (tmp_path / "src").exists()  # nothing written outside workdir
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_tools_call_delegate_worker_defaults_to_agy(tmp_path):
    # WO-0023 requirement: delegate_worker's MCP default model must be
    # "agy" (the $0 coding default), not the removed "gemini".
    workdir = tmp_path / "project2"
    workdir.mkdir()
    response = "===FILE: src/bar.py===\nx = 1\n===END FILE===\n===SUMMARY===\nok\n===END SUMMARY===\n"
    proc = _spawn_server(tmp_path, [response])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                     "params": {"name": "delegate_worker",
                                "arguments": {"prompt": "add bar()",
                                              "files": "src/bar.py",
                                              "allow_write": "src/**",
                                              "verify": "true",
                                              "workdir": str(workdir)}}})
        resp = _recv(proc)
        assert "error" not in resp
        assert (workdir / "src" / "bar.py").read_text() == "x = 1\n"
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_tools_call_delegate_agent_returns_summary(tmp_path):
    proc = _spawn_server(tmp_path, [])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                     "params": {"name": "delegate_agent",
                                "arguments": {"prompt": "do agent task",
                                              "workdir": str(tmp_path),
                                              "runner": "agy"}}})
        resp = _recv(proc)
        assert "error" not in resp
        text = resp["result"]["content"][0]["text"]
        assert "agent summary" in text
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_tools_call_delegate_failure_returns_jsonrpc_error(tmp_path):
    # The stubbed provider raises — this must surface as a loud JSON-RPC
    # error, never a silent/successful result.
    proc = _spawn_server(tmp_path, ["__RAISE__"])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                     "params": {"name": "delegate_research",
                                "arguments": {"question": "anything", "model": "test-gemini"}}})
        resp = _recv(proc)
        assert "result" not in resp
        assert resp["error"]["code"] < 0
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_tools_call_budget_abort_returns_jsonrpc_error(tmp_path):
    # Create budget file and audit log that exceeds it
    now_iso = datetime.now(timezone.utc).isoformat()
    vault = tmp_path / "vault" / "data"
    vault.mkdir(parents=True, exist_ok=True)
    (vault / "budgets.json").write_text('{"monthly_usd": 1.0}')
    (vault / "audit.log").write_text(json.dumps({
        "ts": now_iso,
        "cost_usd": 1.5,
    }) + "\n")

    proc = _spawn_server(tmp_path, ["won't be called"])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                     "params": {"name": "delegate_research",
                                "arguments": {"question": "anything", "model": "flash"}}})
        resp = _recv(proc)
        assert "result" not in resp
        assert resp["error"]["code"] == -32000
        assert "BUDGET ABORT: monthly_usd cap exceeded" in resp["error"]["message"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_sequential_tools_call_behaves_correctly(tmp_path):
    proc = _spawn_server(tmp_path, ["ans1", "ans2"])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                     "params": {"name": "delegate_research",
                                "arguments": {"question": "q1", "model": "test-gemini"}}})
        resp1 = _recv(proc)
        assert resp1["result"]["content"][0]["text"].startswith("ans1")

        _send(proc, {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                     "params": {"name": "delegate_research",
                                "arguments": {"question": "q2", "model": "test-gemini"}}})
        resp2 = _recv(proc)
        assert resp2["result"]["content"][0]["text"].startswith("ans2")
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_tools_call_unknown_tool_returns_jsonrpc_error(server_proc):
    _init(server_proc)
    _send(server_proc, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                        "params": {"name": "no_such_tool", "arguments": {}}})
    resp = _recv(server_proc)
    assert "result" not in resp
    assert resp["error"]["code"] == -32602


def test_tools_call_malformed_params_returns_jsonrpc_error(server_proc):
    _init(server_proc)
    _send(server_proc, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                        "params": {"name": "delegate_research",
                                   "arguments": {"question": "hi", "max_output_tokens": 999999}}})
    resp = _recv(server_proc)
    assert "result" not in resp
    assert resp["error"]["code"] == -32602


def test_tools_call_dashboard_push_returns_summary(tmp_path):
    proc = _spawn_server(tmp_path, [])
    try:
        _init(proc)
        _send(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                     "params": {"name": "dashboard_push",
                                "arguments": {"kind": "both"}}})
        resp = _recv(proc)
        assert "error" not in resp
        text = resp["result"]["content"][0]["text"]
        assert "inbox: created (message_id=999)" in text
        assert "tasks: created (message_id=999)" in text
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)


def test_delegate_research_agy_unwrap_log_and_fallback(tmp_path, monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import delegate as d
    import server

    log_file = tmp_path / "agent_123.log"
    log_file.write_text("the answer is 42\n")

    envelope_with_file = (
        "status        : COMPLETED\n"
        f"output saved  : {log_file}\n"
    )

    def fake_agent_delegate(task, runner="agy", model="agy", workdir=None, via=None, **kwargs):
        return envelope_with_file

    monkeypatch.setattr(d, "agent_delegate", fake_agent_delegate)

    res = server.handle_delegate_research({"question": "what is 6x7?"})
    text = res["content"][0]["text"]
    assert "the answer is 42" in text
    assert "status        :" not in text
    assert "cost: $0.000000" in text

    missing_log = tmp_path / "non_existent.log"
    envelope_missing_file = (
        "status        : COMPLETED\n"
        f"output saved  : {missing_log}\n"
    )

    def fake_agent_delegate_missing(task, runner="agy", model="agy", workdir=None, via=None, **kwargs):
        return envelope_missing_file

    monkeypatch.setattr(d, "agent_delegate", fake_agent_delegate_missing)

    res_fallback = server.handle_delegate_research({"question": "what is 6x7?"})
    text_fallback = res_fallback["content"][0]["text"]
    assert "status        : COMPLETED" in text_fallback
    assert "cost: $0.000000" in text_fallback


def test_delegate_research_default_model(tmp_path, monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import delegate as d
    import server

    monkeypatch.setattr(d, "MODELS", d.MODELS.copy())
    models_called = []
    def fake_agent_delegate(task, runner="agy", model="agy", workdir=None, via=None, **kwargs):
        models_called.append(model)
        return "status        : COMPLETED\noutput saved  : /dev/null\n"

    monkeypatch.setattr(d, "DATA_DIR", tmp_path)
    monkeypatch.setattr(d, "agent_delegate", fake_agent_delegate)
    monkeypatch.setattr(
        d,
        "agy_served_models",
        lambda *a, **kw: ["gemini-5-hydrogen-low", "gemini-4-hydrogen-low", "gemini-4-neon-high"],
    )

    server.handle_delegate_research({"question": "default test"})
    assert models_called == ["gemini-5-hydrogen-low"]


def test_delegate_research_explicit_model_agy(tmp_path, monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import delegate as d
    import server

    monkeypatch.setattr(d, "MODELS", d.MODELS.copy())
    models_called = []
    def fake_agent_delegate(task, runner="agy", model="agy", workdir=None, via=None, **kwargs):
        models_called.append(model)
        return "status        : COMPLETED\noutput saved  : /dev/null\n"

    monkeypatch.setattr(d, "agent_delegate", fake_agent_delegate)
    monkeypatch.setattr(d, "agy_served_models", lambda *a, **kw: ["gemini-3.9-flash-high", "gemini-3.8-flash-high", "gemini-3.1-pro-high"])

    server.handle_delegate_research({"question": "agy override", "model": "agy"})
    assert models_called == ["gemini-3.1-pro-high"]


def test_agy_alias_is_not_flash(monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    import delegate as d
    monkeypatch.setattr(d, "MODELS", d.MODELS.copy())
    monkeypatch.setattr(d, "agy_served_models", lambda *a, **kw: ["gemini-3.9-flash-high", "gemini-3.8-flash-high", "gemini-3.1-pro-high"])

    assert "-pro-" in d.resolve_model("agy")
    assert "-flash-" in d.resolve_model("gemini-flash")


def test_stale_source_fingerprint_changes_when_file_changes(tmp_path, monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    fake_src = tmp_path / "fakesrc"
    fake_src.mkdir()
    for name in server._WATCHED_SRC_MODULES:
        (fake_src / f"{name}.py").write_text("x = 1\n")
    monkeypatch.setattr(server, "_SRC_DIR", fake_src)

    fp_before = server._fingerprint_sources()
    assert len(fp_before) == len(server._WATCHED_SRC_MODULES)

    target = fake_src / "delegate.py"
    target.write_text(target.read_text() + "extra_line = True\n")

    fp_after = server._fingerprint_sources()
    assert fp_after != fp_before
    assert fp_after[str(target)] != fp_before[str(target)]


def test_stale_source_warning_appears_only_on_mismatch(tmp_path, monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    fake_src = tmp_path / "fakesrc2"
    fake_src.mkdir()
    for name in server._WATCHED_SRC_MODULES:
        (fake_src / f"{name}.py").write_text("x = 1\n")
    monkeypatch.setattr(server, "_SRC_DIR", fake_src)
    monkeypatch.setattr(server, "_STARTUP_FINGERPRINT", server._fingerprint_sources())

    def fake_handler(args):
        return server._text_result("clean result")
    monkeypatch.setitem(server.TOOL_HANDLERS, "send_note", fake_handler)

    resp_clean = server.handle_tools_call(1, {"name": "send_note", "arguments": {}})
    text_clean = resp_clean["result"]["content"][0]["text"]
    assert "STALE CODE WARNING" not in text_clean
    assert resp_clean["result"]["isError"] is False

    target = fake_src / "delegate.py"
    target.write_text(target.read_text() + "changed = True\n")

    resp_stale = server.handle_tools_call(2, {"name": "send_note", "arguments": {}})
    text_stale = resp_stale["result"]["content"][0]["text"]
    assert "STALE CODE WARNING" in text_stale
    assert "delegate.py" in text_stale


def test_reexec_skipped_when_import_succeeds(monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    monkeypatch.setattr(server, "_db_dep_importable", lambda: True)

    def fake_execv(prog, args):
        raise AssertionError("execv must not be called")

    monkeypatch.setattr(server.os, "execv", fake_execv)
    monkeypatch.delenv("AI_ROUTER_MCP_REEXEC_DONE", raising=False)
    server._maybe_reexec_into_venv()


def test_reexec_fires_when_import_fails_and_venv_exists(tmp_path, monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    monkeypatch.setattr(server, "_db_dep_importable", lambda: False)
    fake_python = tmp_path / "fake_python"
    fake_python.touch()
    monkeypatch.setattr(server, "_venv_python", lambda: fake_python)

    execv_calls = []

    def fake_execv(prog, args):
        execv_calls.append((prog, args))

    monkeypatch.setattr(server.os, "execv", fake_execv)
    monkeypatch.setattr(server.sys, "executable", str(tmp_path / "other_python"))
    monkeypatch.delenv("AI_ROUTER_MCP_REEXEC_DONE", raising=False)

    server._maybe_reexec_into_venv()

    assert len(execv_calls) == 1
    assert execv_calls[0][0] == str(fake_python)
    assert os.environ.get("AI_ROUTER_MCP_REEXEC_DONE") == "1"


def test_reexec_guard_fires_at_most_once(tmp_path, monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    monkeypatch.setattr(server, "_db_dep_importable", lambda: False)
    fake_python = tmp_path / "fake_python"
    fake_python.touch()
    monkeypatch.setattr(server, "_venv_python", lambda: fake_python)

    execv_calls = []

    def fake_execv(prog, args):
        execv_calls.append((prog, args))

    monkeypatch.setattr(server.os, "execv", fake_execv)
    monkeypatch.setattr(server.sys, "executable", str(tmp_path / "other_python"))
    monkeypatch.setenv("AI_ROUTER_MCP_REEXEC_DONE", "1")

    server._maybe_reexec_into_venv()

    assert len(execv_calls) == 0


def test_reexec_skipped_when_no_venv(tmp_path, monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    monkeypatch.setattr(server, "_db_dep_importable", lambda: False)
    fake_python = tmp_path / "does_not_exist"
    monkeypatch.setattr(server, "_venv_python", lambda: fake_python)

    def fake_execv(prog, args):
        raise AssertionError("execv must not be called")

    monkeypatch.setattr(server.os, "execv", fake_execv)
    monkeypatch.delenv("AI_ROUTER_MCP_REEXEC_DONE", raising=False)

    server._maybe_reexec_into_venv()


def test_module_not_found_names_interpreter_and_fix(monkeypatch):
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import server

    def fake_handler(args):
        raise ModuleNotFoundError("No module named 'psycopg'")

    monkeypatch.setitem(server.TOOL_HANDLERS, "rules_lookup", fake_handler)

    resp = server.handle_tools_call(1, {"name": "rules_lookup", "arguments": {}})
    assert "error" in resp
    msg = resp["error"]["message"]
    assert sys.executable in msg
    assert "Fix:" in msg or ".venv" in msg


def test_rag_status_returns_freshness_and_trailer(monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import rag_ingest
    import server

    fake_freshness = {
        "rules": {"last_ingest": "2026-09-09T00:00:00+00:00", "status": "ok", "last_error": None, "docs": 12, "chunks": 48, "stale": False},
        "skills": {"last_ingest": "2026-09-09T00:00:00+00:00", "status": "ok", "last_error": None, "docs": 5, "chunks": 20, "stale": False},
        "sessions": {"last_ingest": None, "status": "failed", "last_error": "Never ingested", "docs": 0, "chunks": 0, "stale": True},
        "code": {"last_ingest": "2026-09-09T00:00:00+00:00", "status": "ok", "last_error": None, "docs": 100, "chunks": 500, "stale": False},
    }
    monkeypatch.setattr(rag_ingest, "rag_freshness", lambda: fake_freshness)

    res = server.handle_rag_status({})
    assert res["isError"] is False
    text = res["content"][0]["text"]
    assert f"v{server.SERVER_VERSION}" in text
    assert sys.executable in text
    body = text.rsplit("\n\n[", 1)[0]
    parsed = json.loads(body)
    assert parsed["interpreter"] == sys.executable
    assert parsed["server_version"] == server.SERVER_VERSION
    assert parsed["collections"]["code"]["chunks"] == 500
    assert parsed["collections"]["sessions"]["stale"] is True


def test_code_lookup_path_prefix_non_match_lists_indexed_repos(monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import code_index as ci
    import server

    monkeypatch.setattr(ci, "cmd_search", lambda args, repo=None: None)
    monkeypatch.setattr(ci, "list_indexed_repos", lambda: ["Arix", "ai-router", "parsi-rtl"])

    res = server.handle_code_lookup({"query": "foo", "path_prefix": "does-not-exist/"})
    text = res["content"][0]["text"]
    assert "path_prefix" in text
    assert "matches no indexed repo" in text
    assert "indexed repos are: Arix, ai-router, parsi-rtl" in text
    assert f"v{server.SERVER_VERSION}" in text
    assert sys.executable in text


def test_code_lookup_and_rules_lookup_include_server_trailer(monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import code_index as ci
    import rules_index as ri
    import server

    def fake_code_search(args, repo=None):
        print("src/foo.py:1-5 [foo]\ndef foo(): pass")

    def fake_rules_search(args):
        print("000-core.md:1-10\ncore rule")

    monkeypatch.setattr(ci, "cmd_search", fake_code_search)
    monkeypatch.setattr(ri, "cmd_search", fake_rules_search)

    code_res = server.handle_code_lookup({"query": "foo"})
    code_text = code_res["content"][0]["text"]
    assert "src/foo.py:1-5 [foo]" in code_text
    assert f"v{server.SERVER_VERSION}" in code_text
    assert sys.executable in code_text

    rules_res = server.handle_rules_lookup({"query": "core", "collection": "rules"})
    rules_text = rules_res["content"][0]["text"]
    assert "000-core.md:1-10" in rules_text
    assert f"v{server.SERVER_VERSION}" in rules_text
    assert sys.executable in rules_text


def test_code_lookup_with_path_prefix_non_empty_result_no_false_non_match(monkeypatch):
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    if str(MCP_DIR) not in sys.path:
        sys.path.insert(0, str(MCP_DIR))
    import code_index as ci
    import server

    def fake_code_search(args, repo=None):
        print("src/a.py:1-3 [a]\ndef a(): pass")

    def fail_list_repos():
        raise AssertionError("list_indexed_repos must not be called when results exist")

    monkeypatch.setattr(ci, "cmd_search", fake_code_search)
    monkeypatch.setattr(ci, "list_indexed_repos", fail_list_repos)

    res = server.handle_code_lookup({"query": "a", "path_prefix": "src/"})
    text = res["content"][0]["text"]
    assert "src/a.py:1-3 [a]" in text
    assert "matches no indexed repo" not in text
    assert f"v{server.SERVER_VERSION}" in text
