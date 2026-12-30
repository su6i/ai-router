import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SRC_DIR = ROOT / "src"
MCP_DIR = ROOT / "mcp"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import delegate as d  # noqa: E402
import server  # noqa: E402


@pytest.fixture
def fake_agent_projects(tmp_path, monkeypatch):
    root = tmp_path / "agent-projects"
    root.mkdir()
    (root / "arix").mkdir()
    monkeypatch.setattr(d, "AGENT_PROJECTS", root)
    monkeypatch.setattr(d, "AUDIT", root / "test_audit.log")
    return root


def _read_only_frontmatter_lines(inbox_dir: Path) -> list[str]:
    files = list(inbox_dir.glob("NOTE-*.md"))
    assert len(files) == 1
    text = files[0].read_text()
    assert text.startswith("---\n")
    end = text.index("\n---\n", 4)
    return text[4:end].splitlines()


def test_send_note_answers_single_string(fake_agent_projects):
    d.send_note("arix", "done", subject="Reply", answers="ARX-REQ-009", notify=False)
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert "answers: ARX-REQ-009" in lines


def test_send_note_answers_list(fake_agent_projects):
    d.send_note(
        "arix",
        "done both",
        subject="Reply",
        answers=["ARX-REQ-009", "ARX-REQ-010"],
        notify=False,
    )
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert "answers: ARX-REQ-009, ARX-REQ-010" in lines


def test_send_note_answers_comma_string_normalized(fake_agent_projects):
    d.send_note(
        "arix",
        "done both",
        answers=" ARX-REQ-009 , , ARX-REQ-010 ",
        notify=False,
    )
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert "answers: ARX-REQ-009, ARX-REQ-010" in lines


def test_send_note_answers_free_form_no_validation(fake_agent_projects):
    d.send_note(
        "arix",
        "free form",
        answers=["CUSTOM-42", "proj/item:7"],
        notify=False,
    )
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert "answers: CUSTOM-42, proj/item:7" in lines


@pytest.mark.parametrize("answers", [None, "", "   ", [], ["", "  "]])
def test_send_note_answers_omitted_or_empty_has_no_answers_line(fake_agent_projects, answers):
    d.send_note("arix", "regular note", subject="Info", answers=answers, notify=False)
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert not any(line.startswith("answers:") for line in lines)
    keys = [line.split(":", 1)[0] for line in lines]
    assert keys == ["from", "to", "created", "priority", "read", "subject"]


def test_send_note_default_call_preserves_frontmatter_shape(fake_agent_projects):
    d.send_note("arix", "plain note", notify=False)
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert not any(line.startswith("answers:") for line in lines)
    keys = [line.split(":", 1)[0] for line in lines]
    assert keys == ["from", "to", "created", "priority", "read"]


def test_mcp_send_note_schema_exposes_answers():
    tool = next(t for t in server.TOOLS if t["name"] == "send_note")
    props = tool["inputSchema"]["properties"]
    assert "answers" in props
    assert "answers" not in tool["inputSchema"].get("required", [])


def test_mcp_handle_send_note_passes_answers_string(fake_agent_projects):
    server.handle_send_note({
        "to_project": "arix",
        "message": "answered via mcp",
        "subject": "MCP Reply",
        "answers": "ARX-REQ-009",
    })
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert "answers: ARX-REQ-009" in lines


def test_mcp_handle_send_note_passes_answers_list(fake_agent_projects):
    server.handle_send_note({
        "to_project": "arix",
        "message": "answered multiple via mcp",
        "answers": ["ARX-REQ-009", "ARX-REQ-010"],
    })
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert "answers: ARX-REQ-009, ARX-REQ-010" in lines


def test_mcp_handle_send_note_omits_answers_when_absent(fake_agent_projects):
    server.handle_send_note({
        "to_project": "arix",
        "message": "not an answer",
    })
    lines = _read_only_frontmatter_lines(fake_agent_projects / "arix" / "workspace" / "inbox")
    assert not any(line.startswith("answers:") for line in lines)
