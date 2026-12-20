import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import delegate as d


def test_send_to_owner_success(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "fake_token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    
    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello, world!")

    mock_post = MagicMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": True, "result": {"message_id": 999}}
    monkeypatch.setattr("httpx.Client.post", mock_post)

    res = d.send_to_owner([str(dummy_file)], "Test Doc")
    assert res == "message_id=999"
    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert kwargs["data"]["chat_id"] == "123456"
    assert "document" in kwargs["files"]


def test_send_to_owner_missing_env(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.delenv("AI_ROUTER_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_OWNER_CHAT_ID", raising=False)
    
    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    with pytest.raises(ValueError, match="AI_ROUTER_BOT_TOKEN or TELEGRAM_OWNER_CHAT_ID not in env"):
        d.send_to_owner([str(dummy_file)], "Test Doc")


def test_send_to_owner_file_not_found(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "fake_token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    
    with pytest.raises(ValueError, match="File not found"):
        d.send_to_owner(["/non/existent/file.md"], "Test")


def test_send_to_owner_api_error(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "fake_token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.side_effect = httpx.HTTPError("Bad Request")
    monkeypatch.setattr("httpx.Client.post", mock_post)

    with pytest.raises(RuntimeError, match="Telegram API error: Bad Request"):
        d.send_to_owner([str(dummy_file)], "Test Doc")


def test_send_to_owner_ok_false_is_loud(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "fake_token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": False, "description": "chat not found"}
    monkeypatch.setattr("httpx.Client.post", mock_post)

    with pytest.raises(RuntimeError, match="Telegram refused test.md: chat not found"):
        d.send_to_owner([str(dummy_file)], "Test Doc")


def test_send_to_owner_multi_file_one_audit_row(monkeypatch, tmp_path):
    audit_file = tmp_path / "audit.log"
    monkeypatch.setattr(d, "AUDIT", audit_file)
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "fake_token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    
    f1 = tmp_path / "f1.md"
    f2 = tmp_path / "f2.md"
    f3 = tmp_path / "f3.md"
    f1.write_text("One")
    f2.write_text("Two")
    f3.write_text("Three")
    
    mock_post = MagicMock()
    call_count = [0]
    
    def side_effect(*args, **kwargs):
        call_count[0] += 1
        m = MagicMock()
        m.status_code = 200
        m.json.return_value = {"ok": True, "result": {"message_id": 100 + call_count[0]}}
        return m
        
    mock_post.side_effect = side_effect
    monkeypatch.setattr("httpx.Client.post", mock_post)
    
    res = d.send_to_owner([str(f1), str(f2), str(f3)], "Multi")
    assert res == "message_id=101,102,103"
    
    lines = audit_file.read_text().strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["message_ids"] == [101, 102, 103]
    assert row["mode"] == "telegram"
    assert row["caller"] == "send_to_owner"
    assert row["outcome"] == "created"


def test_send_to_owner_audit_fail_open(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", Path("/nonexistent-root-xyz/audit.log"))
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "fake_token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    
    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": True, "result": {"message_id": 999}}
    monkeypatch.setattr("httpx.Client.post", mock_post)

    res = d.send_to_owner([str(dummy_file)], "Test Doc")
    assert res == "message_id=999"


def test_send_to_owner_default_bot_uses_ai_router_token(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "router_token_123")
    monkeypatch.setenv("SU6I_YAR_BOT_TOKEN", "yar_token_456")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": True, "result": {"message_id": 11}}
    monkeypatch.setattr("httpx.Client.post", mock_post)

    res = d.send_to_owner([str(dummy_file)], "Default Bot")
    assert res == "message_id=11"
    called_url = mock_post.call_args[0][0]
    assert "botrouter_token_123/sendDocument" in called_url
    assert "yar_token_456" not in called_url


def test_send_to_owner_su6i_yar_bot_uses_su6i_yar_token(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "router_token_123")
    monkeypatch.setenv("SU6I_YAR_BOT_TOKEN", "yar_token_456")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": True, "result": {"message_id": 22}}
    monkeypatch.setattr("httpx.Client.post", mock_post)

    res = d.send_to_owner([str(dummy_file)], "Yar Bot", bot="su6i-yar")
    assert res == "message_id=22"
    called_url = mock_post.call_args[0][0]
    assert "botyar_token_456/sendDocument" in called_url
    assert "router_token_123" not in called_url


def test_send_to_owner_su6i_yar_missing_token(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "router_token_123")
    monkeypatch.delenv("SU6I_YAR_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    with pytest.raises(ValueError, match="SU6I_YAR_BOT_TOKEN or TELEGRAM_OWNER_CHAT_ID not in env"):
        d.send_to_owner([str(dummy_file)], "Yar Bot", bot="su6i-yar")


def test_send_to_owner_invalid_bot(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "router_token_123")
    monkeypatch.setenv("SU6I_YAR_BOT_TOKEN", "yar_token_456")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    with pytest.raises(ValueError, match=r"Unknown bot 'other'.*ai-router.*su6i-yar"):
        d.send_to_owner([str(dummy_file)], "Bad Bot", bot="other")


def test_send_to_owner_su6i_yar_redacts_token_on_error(monkeypatch, tmp_path):
    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("SU6I_YAR_BOT_TOKEN", "super_secret_yar_tok")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.side_effect = httpx.HTTPError("failed for botsuper_secret_yar_tok/sendDocument")
    monkeypatch.setattr("httpx.Client.post", mock_post)

    with pytest.raises(RuntimeError) as exc_info:
        d.send_to_owner([str(dummy_file)], "Err", bot="su6i-yar")
    assert "super_secret_yar_tok" not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)


def test_mcp_send_to_owner_schema_and_handler(monkeypatch, tmp_path):
    mcp_dir = str(Path(__file__).resolve().parent.parent / "mcp")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import server as mcp_server

    tool = next(t for t in mcp_server.TOOLS if t["name"] == "send_to_owner")
    bot_prop = tool["inputSchema"]["properties"]["bot"]
    assert bot_prop["enum"] == ["ai-router", "su6i-yar"]
    assert bot_prop["default"] == "ai-router"
    assert "bot" not in tool["inputSchema"]["required"]

    monkeypatch.setattr(d, "AUDIT", tmp_path / "audit.log")
    monkeypatch.setenv("AI_ROUTER_BOT_TOKEN", "router_tok")
    monkeypatch.setenv("SU6I_YAR_BOT_TOKEN", "yar_tok")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")

    dummy_file = tmp_path / "test.md"
    dummy_file.write_text("Hello")

    mock_post = MagicMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json.return_value = {"ok": True, "result": {"message_id": 77}}
    monkeypatch.setattr("httpx.Client.post", mock_post)

    res_default = mcp_server.handle_send_to_owner({"files": [str(dummy_file)], "title": "T"})
    assert res_default["content"][0]["text"] == "message_id=77"
    assert "botrouter_tok/sendDocument" in mock_post.call_args[0][0]

    res_yar = mcp_server.handle_send_to_owner(
        {"files": [str(dummy_file)], "title": "T", "bot": "su6i-yar"}
    )
    assert res_yar["content"][0]["text"] == "message_id=77"
    assert "botyar_tok/sendDocument" in mock_post.call_args[0][0]

    with pytest.raises(ValueError, match=r"Unknown bot 'nope'.*ai-router.*su6i-yar"):
        mcp_server.handle_send_to_owner({"files": [str(dummy_file)], "title": "T", "bot": "nope"})

    with pytest.raises(ValueError, match="'bot' must be a string"):
        mcp_server.handle_send_to_owner({"files": [str(dummy_file)], "title": "T", "bot": 123})
