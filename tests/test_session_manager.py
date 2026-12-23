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
