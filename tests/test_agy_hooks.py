"""Tests for all Antigravity (agy) lifecycle hooks under hooks/agy/."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

HOOKS_AGY_DIR = Path(__file__).resolve().parent.parent / "hooks" / "agy"
sys.path.insert(0, str(HOOKS_AGY_DIR))

import common  # noqa: E402
import notice_flush  # noqa: E402
import post_tool_ops  # noqa: E402
import pre_tool_guard  # noqa: E402
import session_start  # noqa: E402
import stop_ops  # noqa: E402


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)
    return root


# ── common.py ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("model_name,expected", [
    ("gemini-helium-medium", True),
    ("gemini-4-hydrogen-low", True),
    ("claude-sonnet-5-5-medium", True),
    ("gemini-4-neon-high", False),
    ("gemini-4-carbon-high", False),
    ("auto", False),
    ("", False),
])
def test_is_weaker_subagent_by_model(monkeypatch, model_name, expected):
    monkeypatch.delenv("SU6I_SUBAGENT", raising=False)
    monkeypatch.delenv("SU6I_LAYER2", raising=False)
    assert common.is_weaker_subagent({"modelName": model_name}) is expected


def test_is_weaker_subagent_by_env(monkeypatch):
    monkeypatch.setenv("SU6I_SUBAGENT", "1")
    monkeypatch.delenv("SU6I_LAYER2", raising=False)
    assert common.is_weaker_subagent({"modelName": "gemini-4-neon-high"}) is True


def test_unquote_arg():
    assert common.unquote_arg('"/tmp/foo.py"') == "/tmp/foo.py"
    assert common.unquote_arg('{"repo": "ai-router", "query": "x"}') == {"repo": "ai-router", "query": "x"}
    assert common.unquote_arg('["a", "b"]') == ["a", "b"]
    assert common.unquote_arg("plain") == "plain"
    assert common.unquote_arg('"{bad') == '"{bad'
    assert common.unquote_arg(42) == 42


def test_get_context_tokens_agy_and_claude_fallback(tmp_path):
    agy_tp = _write_jsonl(tmp_path / "agy.jsonl", [
        {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "cache_read_tokens": 3000},
        {"type": "PLANNER_RESPONSE", "input_tokens": 500, "cache_read_tokens": 45000},
    ])
    assert common.get_context_tokens(str(agy_tp)) == 45500

    claude_tp = _write_jsonl(tmp_path / "claude.jsonl", [
        {
            "type": "assistant",
            "message": {
                "usage": {
                    "input_tokens": 1000,
                    "cache_read_input_tokens": 2000,
                    "cache_creation_input_tokens": 300,
                }
            },
        }
    ])
    assert common.get_context_tokens(str(claude_tp)) == 3300
    assert common.get_context_tokens(str(tmp_path / "missing.jsonl")) == 0


def test_parse_recent_tools_double_encoded(tmp_path):
    target = str(tmp_path / "mod.py")
    tp = _write_jsonl(tmp_path / "t.jsonl", [
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "write_file", "args": {"Path": json.dumps(target)}},
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": json.dumps("ai-router"),
                        "ToolName": json.dumps("code_lookup"),
                        "Arguments": json.dumps({"query": "foo"}),
                    },
                },
            ],
        }
    ])
    is_written, has_lookup = common.parse_recent_tools(str(tp), target, recent_n=5)
    assert is_written is True
    assert has_lookup is True


def test_extract_conversation_text_strips_scrubs_and_detects_edits(tmp_path):
    fake_key = "sk-" + "1234567890abcdefghijklmnop"
    tp = _write_jsonl(tmp_path / "conv.jsonl", [
        {
            "type": "USER_INPUT",
            "content": (
                f"<USER_REQUEST>Fix bug with key {fake_key}</USER_REQUEST>"
                "<ADDITIONAL_METADATA>os=mac</ADDITIONAL_METADATA>"
            ),
        },
        {
            "type": "PLANNER_RESPONSE",
            "content": "Updating now.",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": json.dumps("git commit -m 'fix'")}},
            ],
        },
    ])
    text, user_turns, has_edits = common.extract_conversation_text(str(tp))
    assert user_turns == 1
    assert has_edits is True
    assert "<USER_REQUEST>" not in text
    assert "<ADDITIONAL_METADATA>" not in text
    assert fake_key not in text
    assert "[REDACTED]" in text
    assert "Fix bug" in text


def test_queue_and_drain_notices(tmp_path):
    payload = {"artifactDirectoryPath": str(tmp_path / "art"), "conversationId": "c1"}
    assert common.drain_notices(payload) == []
    common.queue_notice(payload, "hello user", user_only=True)
    common.queue_notice(payload, "hello model", user_only=False)
    drained = common.drain_notices(payload)
    assert drained == [
        {"text": "hello user", "user_only": True},
        {"text": "hello model", "user_only": False},
    ]
    assert common.drain_notices(payload) == []


# ── pre_tool_guard.py ────────────────────────────────────────────────────────

def test_check_delegate_nudge(monkeypatch, tmp_path):
    monkeypatch.delenv("DELEGATE_NUDGE", raising=False)
    monkeypatch.delenv("SU6I_SUBAGENT", raising=False)
    monkeypatch.delenv("SU6I_LAYER2", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    big_code = "\n".join(f"x_{i} = {i}" for i in range(45))
    small_code = "\n".join(f"x_{i} = {i}" for i in range(20))

    # Avoid tmpdir bypass by using a non-temp path for target string
    fake_repo_py = "/Users/example/@-github/demo/src/big.py"
    fake_repo_md = "/Users/example/@-github/demo/README.md"

    strong = {"modelName": "gemini-4-neon-high", "conversationId": "dn-1"}
    reason = pre_tool_guard.check_delegate_nudge(
        strong, "write_file", {"Content": big_code}, fake_repo_py
    )
    assert reason is not None
    assert "Gemini Helium (Medium)" in reason

    # Second attempt on same file passes
    assert pre_tool_guard.check_delegate_nudge(
        strong, "write_file", {"Content": big_code}, fake_repo_py
    ) is None

    # <= 40 lines passes
    assert pre_tool_guard.check_delegate_nudge(
        {"modelName": "gemini-4-neon-high", "conversationId": "dn-2"},
        "write_file",
        {"Content": small_code},
        fake_repo_py,
    ) is None

    # .md docs pass
    assert pre_tool_guard.check_delegate_nudge(
        {"modelName": "gemini-4-neon-high", "conversationId": "dn-3"},
        "write_file",
        {"Content": big_code},
        fake_repo_md,
    ) is None

    # Weaker subagents pass freely
    for weaker in ("gemini-helium-medium", "gemini-4-hydrogen-low"):
        assert pre_tool_guard.check_delegate_nudge(
            {"modelName": weaker, "conversationId": f"dn-{weaker}"},
            "write_file",
            {"Content": big_code},
            fake_repo_py,
        ) is None


def test_check_layer_guard(monkeypatch, tmp_path):
    monkeypatch.delenv("LAYER_GUARD", raising=False)
    monkeypatch.delenv("SU6I_SUBAGENT", raising=False)
    monkeypatch.delenv("SU6I_LAYER2", raising=False)
    monkeypatch.setattr(pre_tool_guard, "LAYER_GUARD_LOG", tmp_path / "layer-guard.jsonl")

    args = {"ServerName": "ai-router", "ToolName": "delegate_worker"}
    reason = pre_tool_guard.check_layer_guard(
        {"modelName": "gemini-4-neon-high", "conversationId": "lg-1", "cwd": "/tmp"},
        args,
    )
    assert reason is not None
    assert "rule 085" in reason

    assert pre_tool_guard.check_layer_guard(
        {"modelName": "gemini-helium-medium", "conversationId": "lg-2", "cwd": "/tmp"},
        args,
    ) is None

    monkeypatch.setenv("SU6I_LAYER2", "1")
    assert pre_tool_guard.check_layer_guard(
        {"modelName": "gemini-4-neon-high", "conversationId": "lg-3", "cwd": "/tmp"},
        args,
    ) is None


def test_check_workdir_guard(monkeypatch, tmp_path):
    monkeypatch.delenv("WORKDIR_GUARD", raising=False)
    monkeypatch.delenv("CLAUDE_AGENT_ROLE", raising=False)
    monkeypatch.delenv("SU6I_AGENT_ROLE", raising=False)

    gh = tmp_path / "@-github"
    vault = tmp_path / "vault"
    repo_a = _make_git_repo(gh / "repo-a")
    repo_b = _make_git_repo(gh / "repo-b")
    monkeypatch.setattr(common, "GH_ROOT", gh)
    monkeypatch.setattr(common, "VAULT", vault)

    payload = {"cwd": str(repo_a)}

    # WO/workspace leak inside repo working tree
    assert pre_tool_guard.check_workdir_guard(payload, str(repo_a / "workspace" / "notes.md")) is not None
    assert pre_tool_guard.check_workdir_guard(payload, str(gh / "wo" / "wo-1.md")) is not None
    # Manager misplacement under vault/@-github/workspace/wo/wo-1.md
    assert pre_tool_guard.check_workdir_guard(
        payload, str(vault / "@-github" / "workspace" / "wo" / "wo-1.md")
    ) is not None

    # Cross-repo write denied
    assert pre_tool_guard.check_workdir_guard(payload, str(repo_b / "app.py")) is not None

    # Vault writes allowed
    assert pre_tool_guard.check_workdir_guard(
        payload, str(vault / "repo-a" / "workspace" / "SESSION.md")
    ) is None

    # Manager exempt for cross-repo write
    monkeypatch.setenv("SU6I_AGENT_ROLE", "manager")
    assert pre_tool_guard.check_workdir_guard(payload, str(repo_b / "app.py")) is None


def test_check_ai_attribution():
    assert pre_tool_guard.check_ai_attribution('git commit -m "fix\n\nCo-Authored-By: Gemini"') is not None
    assert pre_tool_guard.check_ai_attribution('git commit -m "fix \U0001F916"') is not None
    assert pre_tool_guard.check_ai_attribution('git commit -m "feat: add tests"') is None
    assert pre_tool_guard.check_ai_attribution('echo "Co-Authored-By: Gemini"') is None


def test_check_worker_channel(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    payload = {"conversationId": "wc-1"}

    assert pre_tool_guard.check_worker_channel(payload, 'agy -p "hi"') is not None
    assert pre_tool_guard.check_worker_channel(payload, 'agy -p "hi"') is None  # 2nd attempt passes

    assert pre_tool_guard.check_worker_channel(payload, "codewhale exec foo") is not None
    assert pre_tool_guard.check_worker_channel(payload, "codewhale exec foo") is None

    assert pre_tool_guard.check_worker_channel(payload, "agy") is None


def test_check_code_lookup_read_and_bash(monkeypatch, tmp_path):
    monkeypatch.delenv("AI_ROUTER_LOOKUP_GATE", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("AI_ROUTER_LOOKUP_GATE_LOG", str(tmp_path / "lookup.log"))
    monkeypatch.setattr(pre_tool_guard, "_repo_has_chunks", lambda repo: True)

    repo = _make_git_repo(tmp_path / "myrepo")
    big = repo / "big.py"
    big.write_text("x = 1\n" * 2000, encoding="utf-8")

    empty_tp = _write_jsonl(tmp_path / "empty.jsonl", [{"type": "USER_INPUT", "content": "hi"}])
    payload = {
        "cwd": str(repo),
        "conversationId": "cl-1",
        "transcriptPath": str(empty_tp),
    }

    # 1st large read denied, 2nd passes
    assert pre_tool_guard.check_code_lookup_read(payload, {"Path": str(big)}) is not None
    assert pre_tool_guard.check_code_lookup_read(payload, {"Path": str(big)}) is None

    # 1st raw cat denied, 2nd passes
    assert pre_tool_guard.check_code_lookup_bash(payload, f"cat {big}") is not None
    assert pre_tool_guard.check_code_lookup_bash(payload, f"cat {big}") is None

    # Recent code_lookup in transcript passes
    lookup_tp = _write_jsonl(tmp_path / "lookup.jsonl", [
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": json.dumps("ai-router"),
                        "ToolName": json.dumps("code_lookup"),
                    },
                }
            ],
        }
    ])
    payload_lookup = {
        "cwd": str(repo),
        "conversationId": "cl-2",
        "transcriptPath": str(lookup_tp),
    }
    assert pre_tool_guard.check_code_lookup_read(payload_lookup, {"Path": str(big)}) is None
    assert pre_tool_guard.check_code_lookup_bash(payload_lookup, f"cat {big}") is None

    # Recently written file passes
    written_tp = _write_jsonl(tmp_path / "written.jsonl", [
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "write_file", "args": {"Path": json.dumps(str(big))}},
            ],
        }
    ])
    payload_written = {
        "cwd": str(repo),
        "conversationId": "cl-3",
        "transcriptPath": str(written_tp),
    }
    assert pre_tool_guard.check_code_lookup_read(payload_written, {"Path": str(big)}) is None


def test_maybe_checkpoint_50k_and_precommit(monkeypatch, tmp_path):
    ckpt_dest = tmp_path / "checkpoints"
    monkeypatch.setattr(pre_tool_guard, "CHECKPOINT_DEST", ckpt_dest)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    tp = _write_jsonl(tmp_path / "tr.jsonl", [
        {"type": "PLANNER_RESPONSE", "input_tokens": 55_000, "cache_read_tokens": 0},
    ])
    payload = {
        "conversationId": "ckpt-1234",
        "transcriptPath": str(tp),
        "artifactDirectoryPath": str(tmp_path / "art"),
    }

    pre_tool_guard.maybe_checkpoint(payload, "read_file", {"Path": "/x"})
    files_50k = list(ckpt_dest.glob("*_50k_*.jsonl"))
    assert len(files_50k) == 1
    notices = common.drain_notices(payload)
    assert len(notices) == 1 and "50" in notices[0]["text"]

    pre_tool_guard.maybe_checkpoint(payload, "run_command", {"CommandLine": "git commit -m 'x'"})
    files_pc = list(ckpt_dest.glob("*_precommit_*.jsonl"))
    assert len(files_pc) == 1
    notices_pc = common.drain_notices(payload)
    assert len(notices_pc) == 1


# ── post_tool_ops.py ─────────────────────────────────────────────────────────

def test_maybe_context_warn_100k_and_150k_once_each(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    tp = tmp_path / "tr.jsonl"
    payload = {
        "conversationId": "cw-1",
        "transcriptPath": str(tp),
        "artifactDirectoryPath": str(tmp_path / "art"),
    }

    _write_jsonl(tp, [{"type": "PLANNER_RESPONSE", "input_tokens": 105_000, "cache_read_tokens": 0}])
    post_tool_ops.maybe_context_warn(payload)
    n1 = common.drain_notices(payload)
    assert len(n1) == 1 and "100k" in n1[0]["text"] and n1[0]["user_only"] is False

    # Same 100k threshold does not repeat
    post_tool_ops.maybe_context_warn(payload)
    assert common.drain_notices(payload) == []

    # Crossing 150k queues once
    _write_jsonl(tp, [{"type": "PLANNER_RESPONSE", "input_tokens": 155_000, "cache_read_tokens": 0}])
    post_tool_ops.maybe_context_warn(payload)
    n2 = common.drain_notices(payload)
    assert len(n2) == 1 and "150k" in n2[0]["text"]

    post_tool_ops.maybe_context_warn(payload)
    assert common.drain_notices(payload) == []


def test_maybe_autosave_digest_triggers_on_50k_and_git_commit(monkeypatch, tmp_path):
    monkeypatch.delenv("SESSION_AUTOSAVE", raising=False)
    monkeypatch.delenv("SESSION_AUTOSAVE_TOKENS", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(common, "VAULT", tmp_path / "vault")

    spawned: list[list[str]] = []
    monkeypatch.setattr(post_tool_ops, "_spawn_detached", lambda cmd, log_path=None: spawned.append(cmd))

    tp = _write_jsonl(tmp_path / "tr.jsonl", [
        {"type": "PLANNER_RESPONSE", "input_tokens": 52_000, "cache_read_tokens": 0},
    ])
    payload = {
        "conversationId": "as-1",
        "transcriptPath": str(tp),
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(tmp_path / "art"),
    }

    post_tool_ops.maybe_autosave_digest(payload, "read_file", {"Path": "/x"})
    assert len(spawned) == 1
    assert "52k-tokens" in spawned[0]

    # Same token count without commit does not re-trigger
    post_tool_ops.maybe_autosave_digest(payload, "read_file", {"Path": "/y"})
    assert len(spawned) == 1

    # git commit triggers with --force
    post_tool_ops.maybe_autosave_digest(payload, "run_command", {"CommandLine": "git commit -m 'save'"})
    assert len(spawned) == 2
    assert "git-commit" in spawned[1]
    assert "--force" in spawned[1]


def test_in_sessions_corpus(monkeypatch, tmp_path):
    vault = tmp_path / "vault"
    monkeypatch.setattr(common, "VAULT", vault)
    assert post_tool_ops._in_sessions_corpus(str(vault / "_memory" / "TODO.md")) is True
    assert post_tool_ops._in_sessions_corpus(str(vault / "ai-router" / "workspace" / "SESSION.md")) is True
    assert post_tool_ops._in_sessions_corpus(str(vault / "ai-router" / "workspace" / ".hidden.md")) is False
    assert post_tool_ops._in_sessions_corpus(str(vault / "ai-router" / "notes" / "other.md")) is False
    assert post_tool_ops._in_sessions_corpus(str(tmp_path / "outside.md")) is False


# ── notice_flush.py ──────────────────────────────────────────────────────────

def test_notice_flush_protojson(monkeypatch, tmp_path, capsys):
    payload = {"artifactDirectoryPath": str(tmp_path / "art"), "conversationId": "nf-1"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    notice_flush.main()
    assert json.loads(capsys.readouterr().out) == {}

    common.queue_notice(payload, "ui only note", user_only=True)
    common.queue_notice(payload, "model warning", user_only=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    notice_flush.main()
    out = json.loads(capsys.readouterr().out)
    steps = out["injectSteps"]
    assert len(steps) == 2
    assert steps[0]["systemMessage"]["systemMessage"] == ""
    assert steps[0]["systemMessage"]["metadata"]["user_markdown"] == "ui only note"
    assert steps[1]["systemMessage"]["systemMessage"] == "model warning"


# ── stop_ops.py ──────────────────────────────────────────────────────────────

def test_check_heavy_session_gate(monkeypatch, tmp_path):
    monkeypatch.delenv("SESSION_SAVE_GATE", raising=False)
    monkeypatch.delenv("SU6I_SUBAGENT", raising=False)
    monkeypatch.delenv("SU6I_LAYER2", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    gh = tmp_path / "@-github"
    vault = tmp_path / "vault"
    repo = _make_git_repo(gh / "demo")
    monkeypatch.setattr(common, "GH_ROOT", gh)
    monkeypatch.setattr(common, "VAULT", vault)

    tp = tmp_path / "heavy.jsonl"
    tp.write_text("x" * 210_000, encoding="utf-8")

    payload = {
        "cwd": str(repo),
        "conversationId": "hs-1",
        "transcriptPath": str(tp),
        "modelName": "gemini-4-neon-high",
    }

    # Skips when continuationActive=True
    assert stop_ops.check_heavy_session_gate({**payload, "continuationActive": True}) is None

    # Skips for weaker subagent
    assert stop_ops.check_heavy_session_gate({**payload, "modelName": "gemini-helium-medium"}) is None

    # Triggers once when transcript > 200KB and SESSION.md untouched
    reason = stop_ops.check_heavy_session_gate(payload)
    assert reason is not None and "SESSION.md" in reason

    # Skips on 2nd call (once_marker)
    assert stop_ops.check_heavy_session_gate(payload) is None


def test_maybe_snapshot_repo_deduplicates(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    gh = tmp_path / "home" / "@-github"
    vault = tmp_path / "vault"
    repo = _make_git_repo(gh / "snaprepo")
    monkeypatch.setattr(common, "GH_ROOT", gh)
    monkeypatch.setattr(common, "VAULT", vault)

    payload = {"cwd": str(repo), "conversationId": "snap-1"}
    stop_ops.maybe_snapshot_repo(payload)
    stop_ops.maybe_snapshot_repo(payload)

    sess = vault / "snaprepo" / "workspace" / "SESSION.md"
    assert sess.is_file()
    assert sess.read_text(encoding="utf-8").count("session: snap-1") == 1


def test_check_advisories_bare_list_and_repeated_paragraphs(tmp_path):
    para = (
        "This is a deliberately long repeated paragraph that exceeds one hundred and twenty characters "
        "so duplication detection fires reliably in tests. "
    ) * 3
    tp = _write_jsonl(tmp_path / "adv.jsonl", [
        {"type": "PLANNER_RESPONSE", "content": f"First turn.\n\n{para.strip()}"},
        {
            "type": "PLANNER_RESPONSE",
            "content": f"1. Bare decision item without ID\n\n{para.strip()}",
        },
    ])
    payload = {
        "transcriptPath": str(tp),
        "artifactDirectoryPath": str(tmp_path / "art"),
        "conversationId": "adv-1",
    }
    stop_ops.check_advisories(payload)
    notices = common.drain_notices(payload)
    texts = [n["text"] for n in notices]
    assert all(n["user_only"] is True for n in notices)
    assert any("Rule 075" in t for t in texts)
    assert any("D-125" in t for t in texts)


# ── session_start.py ─────────────────────────────────────────────────────────

def test_session_start_build_context(monkeypatch, tmp_path):
    vault = tmp_path / "vault"
    slug = "myproj"
    ws = vault / slug / "workspace"
    inbox = ws / "inbox"
    mem = vault / "_memory"
    inbox.mkdir(parents=True)
    mem.mkdir(parents=True)

    (ws / "HANDOFF.md").write_text("Next step: ship hooks", encoding="utf-8")
    (ws / "SESSION.md").write_text("Previous session summary", encoding="utf-8")
    (mem / "TODO.md").write_text(
        f"## {slug}\n- [ ] Write unit tests\n- [x] Already done\n\n## other\n- [ ] Ignore me\n",
        encoding="utf-8",
    )
    (inbox / "NOTE-1.md").write_text("note", encoding="utf-8")

    monkeypatch.setattr(common, "VAULT", vault)
    monkeypatch.setattr(session_start, "_rag_brief", lambda cwd, tp: "")
    monkeypatch.setattr(session_start, "_id_alloc_warning", lambda: "")

    repo = tmp_path / slug
    repo.mkdir()
    tp = str(tmp_path / "current_transcript.jsonl")
    ctx = session_start.build_context(str(repo), tp)

    assert "Next step: ship hooks" in ctx
    assert "Previous session summary" in ctx
    assert "Write unit tests" in ctx
    assert "Ignore me" not in ctx
    assert "NOTE-1.md" in ctx
    assert tp in ctx
