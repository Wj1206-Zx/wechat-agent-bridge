"""Unit tests for SessionManager slash commands, allowlist, and task cancellation."""

from __future__ import annotations

import asyncio

import pytest

from wechat_agent_bridge.backends.mock import MockBackend
from wechat_agent_bridge.session_manager import SessionManager


@pytest.mark.asyncio
async def test_multi_turn_and_new_command_resets_session() -> None:
    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01)},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    await manager.handle_message("u1", "第一问", capture)
    await manager.wait_for_user("u1")
    first_session_id = manager.get_session("u1").session_id
    assert len(manager.get_session("u1").history) == 2

    await manager.handle_message("u1", "/new", capture)
    assert manager.get_session("u1").session_id != first_session_id
    assert manager.get_session("u1").history == []
    assert "已开启新会话" in replies[-1]


@pytest.mark.asyncio
async def test_stop_cancels_in_flight_task() -> None:
    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01, slow_delay=5.0)},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    await manager.handle_message("u2", "执行一个慢任务", capture)
    await asyncio.sleep(0.05)
    assert manager.get_session("u2").active_task is not None

    await manager.handle_message("u2", "/stop", capture)
    assert any("已停止当前正在执行的任务" in r for r in replies)
    assert manager.get_session("u2").active_task is None
    assert manager.get_session("u2").history == []


@pytest.mark.asyncio
async def test_allowlist_blocks_unauthorized_users() -> None:
    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01)},
        default_backend="mock",
        allowlist_provider=lambda: {"owner@im.wechat"},
    )

    async def capture(text: str) -> None:
        replies.append(text)

    await manager.handle_message("stranger@im.wechat", "帮我删文件", capture)
    assert len(replies) == 1
    assert "白名单" in replies[0]


@pytest.mark.asyncio
async def test_backend_switch_command() -> None:
    replies: list[str] = []
    manager = SessionManager(
        backends={
            "mock": MockBackend(normal_delay=0.01),
            "openai": MockBackend(normal_delay=0.01),
        },
        default_backend="mock",
    )

    async def capture(text: str) -> None:
        replies.append(text)

    await manager.handle_message("u3", "/backend openai", capture)
    assert manager.get_session("u3").backend_name == "openai"
    assert "已切换当前会话引擎为 `openai`" in replies[-1]


@pytest.mark.asyncio
async def test_image_followed_by_text_merges_into_single_turn() -> None:
    from wechat_agent_bridge.backends.base import MediaAttachment

    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01)},
        default_backend="mock",
        media_merge_delay=0.3,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    img = MediaAttachment(kind="image", local_path="D:/dev/fake.png", mime_type="image/png")
    await manager.handle_message("u4", "[用户发送了一张微信图片]", capture, attachments=[img])
    await asyncio.sleep(0.05)
    await manager.handle_message("u4", "这个题咋做", capture)
    await manager.wait_for_user("u4")

    assert len(replies) == 1
    assert "这个题咋做" in replies[0]
    assert "image" in replies[0]


@pytest.mark.asyncio
async def test_text_followed_by_delayed_image_merges_into_single_turn() -> None:
    from wechat_agent_bridge.backends.base import MediaAttachment

    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01)},
        default_backend="mock",
        media_merge_delay=0.3,
        text_merge_delay=0.25,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    img = MediaAttachment(kind="image", local_path="D:/dev/delayed.jpg", mime_type="image/jpeg")
    await manager.handle_message("u5", "这个题咋做", capture)
    await asyncio.sleep(0.05)
    await manager.handle_message("u5", "[用户发送了一张微信图片]", capture, attachments=[img])
    await manager.wait_for_user("u5")

    assert len(replies) == 1
    assert "这个题咋做" in replies[0]
    assert "image" in replies[0]


@pytest.mark.asyncio
async def test_message_arriving_while_running_is_queued_not_dropped() -> None:
    from wechat_agent_bridge.backends.base import MediaAttachment

    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.12)},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    img = MediaAttachment(kind="image", local_path="D:/dev/q.jpg", mime_type="image/jpeg")
    await manager.handle_message("u6", "先问个问题", capture)
    await asyncio.sleep(0.02)
    await manager.handle_message("u6", "[用户发送了一张微信图片]", capture, attachments=[img])
    await manager.wait_for_user("u6")

    assert any("已收到并加入队列" in r for r in replies)
    assert any("image" in r for r in replies)


@pytest.mark.asyncio
async def test_model_command_and_badge_and_typing_indicator() -> None:
    from wechat_agent_bridge.backends.antigravity import format_antigravity_model_label

    assert format_antigravity_model_label("gemini-helium-high") == "Antigravity · Helium (he) · high"
    assert format_antigravity_model_label("gemini-4-neon-medium") == "Antigravity · Neon (ne) · medium"
    assert format_antigravity_model_label("gemini-4-hydrogen-tiered-high") == "Antigravity · Hydrogen (hy) · high"
    assert format_antigravity_model_label("gemini-4-carbon-high") == "Antigravity · Carbon (ca) · high"

    replies: list[str] = []
    typing_events: list[bool] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.05)},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    async def capture_typing(state: bool) -> None:
        typing_events.append(state)

    await manager.handle_message("u7", "/model he", capture)
    assert manager.get_session("u7").model_override == "he"

    await manager.handle_message("u7", "你好", capture, on_typing=capture_typing)
    await manager.wait_for_user("u7")

    assert any("—— Mock · he" in r for r in replies)
    assert typing_events[0] is True
    assert typing_events[-1] is False


@pytest.mark.asyncio
async def test_antigravity_model_alias_resolution_and_error_matching() -> None:
    from wechat_agent_bridge.backends.antigravity import (
        AntigravityBackend,
        _match_available_model_from_error,
        format_antigravity_model_label,
    )

    resolve = AntigravityBackend._resolve_model_target
    assert resolve("he") == ("gemini-helium-high", "flash")
    assert resolve("helium") == ("gemini-helium-high", "flash")
    assert resolve("he low") == ("gemini-helium-low", "flash")
    assert resolve("he-med") == ("gemini-helium-medium", "flash")
    assert resolve("ne") == ("gemini-4-neon-high", "pro")
    assert resolve("ne xhigh") == ("gemini-4-neon-xhigh", "pro")
    assert resolve("ca") == ("gemini-4-carbon-high", "pro")
    assert resolve("hy") == ("gemini-4-hydrogen-high", "flash")
    assert resolve("opus") == ("claude-opus-5-5-high", "pro")
    assert resolve("sonnet") == ("claude-sonnet-5-5-high", "pro")
    assert resolve("flash") == ("flash", "flash")
    assert resolve("pro") == ("pro", "pro")
    assert resolve("gemini-helium-low") == ("gemini-helium-low", "flash")
    assert resolve("gemini-3.5-flash-lite") == ("gemini-3.5-flash-lite", "flash")

    assert format_antigravity_model_label("claude-opus-5-5-high") == "Antigravity · Claude Opus · high"
    assert format_antigravity_model_label("claude-sonnet-5-5-medium") == "Antigravity · Claude Sonnet · medium"

    err_payload = (
        '{"code":"invalid_argument","message":"invalid_argument: unknown model \\"gemini-helium\\"; '
        "available models: claude-opus-5-5-high, claude-sonnet-5-5-medium, "
        "gemini-4-neon-medium, gemini-helium-high, gemini-helium-low, gemini-helium-medium "
        '(error ID: 1ebea13a169449ef842703a1d8703615)"}'
    )
    assert _match_available_model_from_error("gemini-helium", err_payload) == "gemini-helium-high"
    assert _match_available_model_from_error("gemini-helium-xhigh", err_payload) == "gemini-helium-high"
    assert _match_available_model_from_error("gemini-4-neon", err_payload) == "gemini-4-neon-medium"
    assert _match_available_model_from_error("unknown-xyz", err_payload) is None

    replies: list[str] = []
    manager = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01)},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
    )

    async def capture(text: str) -> None:
        replies.append(text)

    session = manager.get_session("u8")
    session.last_model_label = "Antigravity · Hydrogen (hy) · high"
    await manager.handle_message("u8", "/model he low", capture)
    assert session.model_override == "he low"
    assert session.last_model_label == ""
    assert "he low" in replies[-1]


def test_antigravity_cli_env_inherits_system_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    from wechat_agent_bridge.backends.antigravity import AntigravityBackend

    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"},
    )
    env = AntigravityBackend._build_cli_env({"PATH": "C:\\Windows"})
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7897"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert "127.0.0.1" in env["NO_PROXY"]

    explicit = AntigravityBackend._build_cli_env(
        {"HTTP_PROXY": "http://10.0.0.1:8080", "HTTPS_PROXY": "http://10.0.0.1:8080"}
    )
    assert explicit["HTTP_PROXY"] == "http://10.0.0.1:8080"
    assert explicit["HTTPS_PROXY"] == "http://10.0.0.1:8080"


@pytest.mark.asyncio
async def test_antigravity_cli_mode_model_json_and_conversation_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from wechat_agent_bridge.backends.antigravity import AntigravityBackend
    from wechat_agent_bridge.backends.base import MediaAttachment

    assert AntigravityBackend._resolve_cli_model(None) is None
    assert AntigravityBackend._resolve_cli_model("he") == "gemini-helium-high"
    assert AntigravityBackend._resolve_cli_model("ne medium") == "gemini-4-neon-medium"
    assert AntigravityBackend._resolve_cli_model("pro") == "gemini-4-neon-high"
    assert AntigravityBackend._resolve_cli_model("flash") == "gemini-4-hydrogen-high"

    recorded_cmds: list[list[str]] = []

    class FakeProc:
        def __init__(self, payload: dict[str, object], rc: int = 0) -> None:
            self._payload = payload
            self.returncode = rc

        async def communicate(self) -> tuple[bytes, bytes]:
            return json.dumps(self._payload).encode("utf-8"), b""

    responses = [
        {"conversation_id": "conv-abc-123", "status": "SUCCESS", "response": "第一轮回答"},
        {"conversation_id": "conv-abc-123", "status": "SUCCESS", "response": "第二轮回答"},
    ]

    async def fake_exec(*cmd: str, **kwargs: object) -> FakeProc:
        recorded_cmds.append(list(cmd))
        return FakeProc(responses[len(recorded_cmds) - 1])

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    backend = AntigravityBackend(
        cli_path="/usr/local/bin/agy",
        ls_address="",
        csrf_token="",
    )
    monkeypatch.setattr(backend, "_resolve_binary", lambda: "/usr/local/bin/agy")

    r1 = await backend.run_with_meta("sess-1", "你好", [], model_override="he low")
    assert r1.text == "第一轮回答"
    assert r1.model_label == "Antigravity · Helium (he) · low"
    assert "--model" in recorded_cmds[0]
    assert "gemini-helium-low" in recorded_cmds[0]
    assert "--output-format" in recorded_cmds[0]
    assert "--dangerously-skip-permissions" in recorded_cmds[0]
    assert "--conversation" not in recorded_cmds[0]

    img = MediaAttachment(kind="image", local_path="/tmp/test.jpg", mime_type="image/jpeg")
    r2 = await backend.run_with_meta("sess-1", "看这张图", [], attachments=[img], model_override="ne medium")
    assert r2.text == "第二轮回答"
    assert r2.model_label == "Antigravity · Neon (ne) · medium"
    assert "--conversation" in recorded_cmds[1]
    assert "conv-abc-123" in recorded_cmds[1]
    assert "gemini-4-neon-medium" in recorded_cmds[1]
    assert "/tmp/test.jpg" in recorded_cmds[1][recorded_cmds[1].index("-p") + 1]


@pytest.mark.asyncio
async def test_session_persistence_survives_restart(tmp_path: Path) -> None:
    from wechat_agent_bridge.backends.antigravity import AntigravityBackend
    from wechat_agent_bridge.backends.base import MediaAttachment

    state_file = tmp_path / "sessions.json"
    agy1 = AntigravityBackend(cli_path="agy", ls_address="", csrf_token="")
    agy1._cli_conversations["s-fixed"] = "conv-persisted-99"

    manager1 = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01), "antigravity": agy1},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
        state_file=state_file,
    )

    replies: list[str] = []

    async def capture(text: str) -> None:
        replies.append(text)

    await manager1.handle_message("wx-user-1", "/model he low", capture)
    img = MediaAttachment(kind="image", local_path="D:/tmp/q.png", mime_type="image/png")
    await manager1.handle_message("wx-user-1", "这道积分题怎么做", capture, attachments=[img])
    await manager1.wait_for_user("wx-user-1")
    saved_session_id = manager1.get_session("wx-user-1").session_id
    assert state_file.is_file()

    # Recreate fresh SessionManager and AntigravityBackend from disk state
    agy2 = AntigravityBackend(cli_path="agy", ls_address="", csrf_token="")
    manager2 = SessionManager(
        backends={"mock": MockBackend(normal_delay=0.01), "antigravity": agy2},
        default_backend="mock",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
        state_file=state_file,
    )
    restored = manager2.get_session("wx-user-1")
    assert restored.session_id == saved_session_id
    assert restored.model_override == "he low"
    assert len(restored.history) == 2
    assert restored.history[0].content == "这道积分题怎么做"
    assert restored.history[0].attachments[0].local_path == "D:/tmp/q.png"
    assert agy2._cli_conversations.get("s-fixed") == "conv-persisted-99"


@pytest.mark.asyncio
async def test_long_task_progress_broadcast_and_progress_command(tmp_path: Path) -> None:
    import json

    from wechat_agent_bridge.backends.antigravity import AntigravityBackend
    from wechat_agent_bridge.backends.base import AgentBackend, BackendReply, ChatMessage, MediaAttachment, ProgressCallback

    # 1. Verify Antigravity transcript live progress parsing
    conv_id = "conv-progress-test"
    tp = tmp_path / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-helium-high",
                "tool_calls": [{"name": "search_web", "args": {"query": "Google AI Pro Colab"}}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    agy = AntigravityBackend(app_data_dir=tmp_path)
    assert "正在联网检索" in agy._read_live_progress(conv_id)

    # 2. Verify SessionManager throttled progress broadcast + /progress command
    class SlowProgressBackend(AgentBackend):
        name = "slow"

        async def run(self, session_id, prompt, history, attachments=None, model_override=None) -> str:
            return "done"

        async def run_with_meta(
            self,
            session_id: str,
            prompt: str,
            history: list[ChatMessage],
            attachments: list[MediaAttachment] | None = None,
            model_override: str | None = None,
            on_progress: ProgressCallback | None = None,
        ) -> BackendReply:
            if on_progress:
                await on_progress("🔍 正在联网检索资料")
            await asyncio.sleep(0.18)
            if on_progress:
                await on_progress("⚙️ 正在运行命令与检查")
            await asyncio.sleep(0.16)
            return BackendReply(text="全部完成啦！", model_label="Slow · test")

    replies: list[str] = []

    async def capture(text: str) -> None:
        replies.append(text)

    manager = SessionManager(
        backends={"slow": SlowProgressBackend()},
        default_backend="slow",
        media_merge_delay=0.0,
        text_merge_delay=0.0,
        progress_initial_delay=0.08,
        progress_interval=0.12,
    )

    await manager.handle_message("u9", "帮我查一下资料", capture)
    await asyncio.sleep(0.04)
    await manager.handle_message("u9", "/progress", capture)
    await manager.wait_for_user("u9")

    assert any("当前任务进度" in r and "正在联网检索资料" in r for r in replies)
    assert any("⏳ 正在处理中" in r for r in replies)
    assert any("全部完成啦！" in r for r in replies)
    assert manager.get_session("u9").active_progress == ""
