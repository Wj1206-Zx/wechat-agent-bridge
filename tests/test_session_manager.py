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
