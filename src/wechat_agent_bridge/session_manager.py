"""Session management, slash-command routing, allowlist checks, and task cancellation."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .backends.base import AgentBackend, ChatMessage, MediaAttachment

ReplyCallback = Callable[[str], Awaitable[None]]


@dataclass
class UserSession:
    user_id: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    backend_name: str = "mock"
    history: list[ChatMessage] = field(default_factory=list)
    active_task: asyncio.Task[None] | None = None
    active_prompt: str = ""

    def reset(self) -> str:
        self.session_id = uuid.uuid4().hex[:8]
        self.history.clear()
        return self.session_id


class SessionManager:
    """Routes incoming IM messages to slash commands or active AI backends.

    Supported slash commands (matching WeChat IM UX):
    - `/new`                Reset conversation context and start a fresh session
    - `/stop`               Cancel the currently running AI task for this user
    - `/status`             Inspect active session ID, backend, turn count, and task state
    - `/backend <name>`     Switch backend (`antigravity`, `openai`, `mock`)
    - `/help`               Show quick command reference
    """

    def __init__(
        self,
        backends: dict[str, AgentBackend],
        default_backend: str = "mock",
        allowlist_provider: Callable[[], set[str]] | None = None,
    ) -> None:
        if default_backend not in backends:
            raise ValueError(f"Unknown default backend: {default_backend}")
        self.backends = backends
        self.default_backend = default_backend
        self._allowlist_provider = allowlist_provider
        self._sessions: dict[str, UserSession] = {}

    def get_session(self, user_id: str) -> UserSession:
        session = self._sessions.get(user_id)
        if session is None:
            session = UserSession(
                user_id=user_id,
                backend_name=self.default_backend,
            )
            self._sessions[user_id] = session
        return session

    def is_allowed(self, user_id: str) -> bool:
        if self._allowlist_provider is None:
            return True
        allowed = self._allowlist_provider()
        if not allowed:
            return True
        return user_id in allowed

    async def handle_message(
        self,
        user_id: str,
        text: str,
        reply: ReplyCallback,
        attachments: list[MediaAttachment] | None = None,
    ) -> None:
        """Process a single incoming message.

        Slash commands execute immediately (even while a task is running so
        `/stop` can cancel an in-flight task). Regular prompts run in a
        per-user background `asyncio.Task` and deliver results via `reply`.
        """
        if not self.is_allowed(user_id):
            await reply("⛔ 当前账号未在白名单中，已拒绝触发本地 Agent 任务。")
            return

        cleaned = text.strip()
        media_list = list(attachments or [])
        if not cleaned and not media_list:
            return

        session = self.get_session(user_id)

        if cleaned.startswith("/") and not media_list:
            await self._handle_command(session, cleaned, reply)
            return

        if session.active_task and not session.active_task.done():
            await reply(
                "⏳ 上一个任务仍在执行中，请等待完成，或发送 `/stop` 停止当前任务后再提问。"
            )
            return

        session.active_prompt = cleaned or "[媒体消息]"
        task = asyncio.create_task(
            self._run_agent_turn(session, cleaned, media_list, reply),
            name=f"agent-turn-{user_id}-{session.session_id}",
        )
        session.active_task = task

    async def wait_for_user(self, user_id: str) -> None:
        """Await any currently running task for `user_id` (useful for tests/CLI)."""
        session = self._sessions.get(user_id)
        if session and session.active_task:
            try:
                await session.active_task
            except asyncio.CancelledError:
                pass

    async def _handle_command(
        self,
        session: UserSession,
        command_text: str,
        reply: ReplyCallback,
    ) -> None:
        parts = command_text.split()
        cmd = parts[0].lower()

        if cmd == "/new":
            if session.active_task and not session.active_task.done():
                session.active_task.cancel()
                try:
                    await session.active_task
                except asyncio.CancelledError:
                    pass
            old_id = session.session_id
            new_id = session.reset()
            for backend in self.backends.values():
                backend.on_session_reset(old_id)
            await reply(f"✨ 已开启新会话（ID: `{new_id}`），上下文已清空。请直接发消息提问。")
            return

        if cmd == "/stop":
            if session.active_task and not session.active_task.done():
                session.active_task.cancel()
                try:
                    await session.active_task
                except asyncio.CancelledError:
                    pass
                await reply("🛑 已停止当前正在执行的任务。")
            else:
                await reply("ℹ️ 当前没有正在执行的任务。")
            return

        if cmd == "/backend":
            available = ", ".join(sorted(self.backends.keys()))
            if len(parts) < 2:
                await reply(
                    f"当前引擎：`{session.backend_name}`\n"
                    f"可用引擎：{available}\n"
                    "切换示例：`/backend openai` 或 `/backend antigravity`"
                )
                return
            target = parts[1].lower()
            if target not in self.backends:
                await reply(f"❌ 未知引擎 `{target}`，可选：{available}")
                return
            session.backend_name = target
            await reply(
                f"✅ 已切换当前会话引擎为 `{target}`。\n"
                f"状态：{self.backends[target].health_summary()}"
            )
            return

        if cmd == "/status":
            running = bool(session.active_task and not session.active_task.done())
            state = f"执行中（{session.active_prompt[:20]}...）" if running else "空闲"
            turns = len(session.history) // 2
            await reply(
                f"📊 会话状态\n"
                f"• 会话 ID：`{session.session_id}`\n"
                f"• 当前引擎：`{session.backend_name}`\n"
                f"• 已完成轮次：{turns}\n"
                f"• 任务状态：{state}"
            )
            return

        if cmd == "/help":
            await reply(
                "📖 微信 IM × AI Agent 指令说明\n"
                "• 直接发消息：向 AI 提问或交办任务（自动保持多轮上下文）\n"
                "• `/new`：新建会话并清空历史上下文\n"
                "• `/stop`：立即停止当前正在执行的任务\n"
                "• `/backend <name>`：切换 AI 引擎（antigravity / openai / mock）\n"
                "• `/status`：查看当前会话与引擎状态"
            )
            return

        await reply(f"❓ 未知指令 `{cmd}`，发送 `/help` 查看支持的指令。")

    async def _run_agent_turn(
        self,
        session: UserSession,
        prompt: str,
        attachments: list[MediaAttachment],
        reply: ReplyCallback,
    ) -> None:
        backend = self.backends[session.backend_name]
        try:
            answer = await backend.run(
                session_id=session.session_id,
                prompt=prompt,
                history=list(session.history),
                attachments=attachments,
            )
            session.history.append(
                ChatMessage(role="user", content=prompt, attachments=attachments)
            )
            session.history.append(ChatMessage(role="assistant", content=answer))
            await reply(answer)
        except asyncio.CancelledError:
            # Cancellation feedback is sent by `/stop` or `/new`
            raise
        except Exception as exc:
            await reply(f"❌ 执行任务时发生错误：{exc}")
        finally:
            session.active_prompt = ""
            if session.active_task is asyncio.current_task():
                session.active_task = None
