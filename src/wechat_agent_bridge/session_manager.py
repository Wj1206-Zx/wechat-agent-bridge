"""Session management, slash-command routing, allowlist checks, debounce-merge, and queuing."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from .backends.base import AgentBackend, ChatMessage, MediaAttachment
from .formatter import format_for_wechat
from .math_renderer import has_complex_math, render_markdown_math_to_png

logger = logging.getLogger(__name__)

ReplyCallback = Callable[[str], Awaitable[None]]
ImageReplyCallback = Callable[[Path, str], Awaitable[None]]
TypingCallback = Callable[[bool], Awaitable[None]]


@dataclass
class UserSession:
    user_id: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    backend_name: str = "mock"
    model_override: str | None = None
    last_model_label: str = ""
    history: list[ChatMessage] = field(default_factory=list)
    active_task: asyncio.Task[None] | None = None
    active_prompt: str = ""

    # Short debounce buffer so rapid "image + text" or "text + delayed image" merge cleanly
    pending_attachments: list[MediaAttachment] = field(default_factory=list)
    pending_texts: list[str] = field(default_factory=list)
    pending_timer: asyncio.Task[None] | None = None
    pending_reply: ReplyCallback | None = None
    pending_reply_image: ImageReplyCallback | None = None
    pending_typing: TypingCallback | None = None

    # Queue for messages that arrive while a task is already running (never drop images/text)
    queued_attachments: list[MediaAttachment] = field(default_factory=list)
    queued_texts: list[str] = field(default_factory=list)
    queued_reply: ReplyCallback | None = None
    queued_reply_image: ImageReplyCallback | None = None
    queued_typing: TypingCallback | None = None

    def clear_buffers(self) -> None:
        if self.pending_timer and not self.pending_timer.done():
            self.pending_timer.cancel()
        self.pending_timer = None
        self.pending_attachments.clear()
        self.pending_texts.clear()
        self.pending_reply = None
        self.pending_reply_image = None
        self.pending_typing = None
        self.queued_attachments.clear()
        self.queued_texts.clear()
        self.queued_reply = None
        self.queued_reply_image = None
        self.queued_typing = None

    def reset(self) -> str:
        self.clear_buffers()
        self.session_id = uuid.uuid4().hex[:8]
        self.history.clear()
        return self.session_id


_MEDIA_PLACEHOLDER_PREFIXES = (
    "[用户发送了一张微信图片]",
    "[用户发送了一个微信表情包]",
    "[微信表情包：",
    "[用户发送了文件：",
    "[用户发送了媒体消息]",
)


def _is_media_only_text(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return True
    return all(any(ln.startswith(p) for p in _MEDIA_PLACEHOLDER_PREFIXES) for ln in lines)


class SessionManager:
    """Routes incoming IM messages to slash commands or active AI backends.

    Key UX behaviors:
    - Bidirectional debounce merge: merges rapid `image + text` AND `text + delayed image`
      into a single AI turn so WeChat CDN upload delay never splits them.
    - Non-dropping queue: messages arriving while a turn is running are queued and run
      automatically right after the current turn finishes.
    - Slash commands execute immediately (`/new`, `/stop`, `/status`, `/backend`, `/help`).
    """

    def __init__(
        self,
        backends: dict[str, AgentBackend],
        default_backend: str = "mock",
        allowlist_provider: Callable[[], set[str]] | None = None,
        media_merge_delay: float = 4.0,
        text_merge_delay: float = 2.0,
        render_math_dir: Path | None = None,
        math_image_enabled: bool = True,
        show_model_badge: bool = True,
    ) -> None:
        if default_backend not in backends:
            raise ValueError(f"Unknown default backend: {default_backend}")
        self.backends = backends
        self.default_backend = default_backend
        self._allowlist_provider = allowlist_provider
        self.media_merge_delay = media_merge_delay
        self.text_merge_delay = text_merge_delay
        self.render_math_dir = render_math_dir
        self.math_image_enabled = math_image_enabled
        self.show_model_badge = show_model_badge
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
        reply_image: ImageReplyCallback | None = None,
        on_typing: TypingCallback | None = None,
    ) -> None:
        """Process a single incoming message."""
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

        # If a task is currently running, queue incoming messages instead of dropping them!
        if session.active_task and not session.active_task.done():
            first_queued = not session.queued_texts and not session.queued_attachments
            if cleaned:
                session.queued_texts.append(cleaned)
            if media_list:
                session.queued_attachments.extend(media_list)
            session.queued_reply = reply
            session.queued_reply_image = reply_image
            session.queued_typing = on_typing
            if first_queued:
                await reply("📥 已收到并加入队列，上一轮完成后将自动处理（发送 `/stop` 可立即中断当前任务）。")
            return

        # Bidirectional debounce buffer:
        # - Pure media waits `media_merge_delay` (e.g. 4s) for follow-up text
        # - Text waits `text_merge_delay` (e.g. 2s) in case an image finishes uploading right after
        is_media_only = bool(media_list) and _is_media_only_text(cleaned)
        delay = self.media_merge_delay if is_media_only else self.text_merge_delay

        if delay > 0:
            if cleaned:
                session.pending_texts.append(cleaned)
            if media_list:
                session.pending_attachments.extend(media_list)
            session.pending_reply = reply
            session.pending_reply_image = reply_image
            session.pending_typing = on_typing

            # If we now have BOTH real text and media buffered, flush immediately!
            has_real_text = any(not _is_media_only_text(t) for t in session.pending_texts)
            has_media = bool(session.pending_attachments)
            if has_real_text and has_media:
                await self._flush_pending_now(session)
                return

            if session.pending_timer and not session.pending_timer.done():
                session.pending_timer.cancel()
            session.pending_timer = asyncio.create_task(
                self._flush_pending_after_delay(session, delay),
                name=f"debounce-{user_id}",
            )
            return

        self._launch_turn(session, cleaned, media_list, reply, reply_image, on_typing)

    async def wait_for_user(self, user_id: str) -> None:
        """Await pending debounce timers, active tasks, and queued follow-ups (for tests/CLI)."""
        session = self._sessions.get(user_id)
        if not session:
            return
        while True:
            timer = session.pending_timer
            if timer and not timer.done():
                try:
                    await timer
                except asyncio.CancelledError:
                    pass
            task = session.active_task
            if task and not task.done():
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                continue
            if not (session.pending_timer and not session.pending_timer.done()):
                break

    def _launch_turn(
        self,
        session: UserSession,
        prompt: str,
        media_list: list[MediaAttachment],
        reply: ReplyCallback,
        reply_image: ImageReplyCallback | None = None,
        on_typing: TypingCallback | None = None,
    ) -> None:
        session.active_prompt = prompt or "[媒体消息]"
        task = asyncio.create_task(
            self._run_agent_turn(session, prompt, media_list, reply, reply_image, on_typing),
            name=f"agent-turn-{session.user_id}-{session.session_id}",
        )
        session.active_task = task

    async def _flush_pending_now(self, session: UserSession) -> None:
        if session.pending_timer and not session.pending_timer.done():
            session.pending_timer.cancel()
        session.pending_timer = None
        if (not session.pending_texts and not session.pending_attachments) or session.pending_reply is None:
            return
        if session.active_task and not session.active_task.done():
            return
        media_list = list(session.pending_attachments)
        prompt = "\n".join(session.pending_texts).strip() or "[用户发送了媒体消息]"
        reply = session.pending_reply
        reply_image = session.pending_reply_image
        on_typing = session.pending_typing
        session.pending_attachments.clear()
        session.pending_texts.clear()
        session.pending_reply = None
        session.pending_reply_image = None
        session.pending_typing = None
        self._launch_turn(session, prompt, media_list, reply, reply_image, on_typing)

    async def _flush_pending_after_delay(self, session: UserSession, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        await self._flush_pending_now(session)

    async def _handle_command(
        self,
        session: UserSession,
        command_text: str,
        reply: ReplyCallback,
    ) -> None:
        parts = command_text.split()
        cmd = parts[0].lower()

        if cmd == "/new":
            session.clear_buffers()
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
            had_buffered = bool(
                session.pending_texts
                or session.pending_attachments
                or session.queued_texts
                or session.queued_attachments
            )
            session.clear_buffers()
            if session.active_task and not session.active_task.done():
                session.active_task.cancel()
                try:
                    await session.active_task
                except asyncio.CancelledError:
                    pass
                await reply("🛑 已停止当前正在执行的任务（排队消息也已清空）。")
            elif had_buffered:
                await reply("🛑 已清空等待处理的缓存消息。")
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

        if cmd == "/model":
            backend = self.backends[session.backend_name]
            if len(parts) < 2:
                current_desc = session.last_model_label or backend.describe_model(session.model_override)
                await reply(
                    f"🤖 当前模型：{current_desc}\n"
                    "切换指令示例：\n"
                    "• `/model he` 或 `/model he low`（Gemini Helium，支持 `low`/`medium`/`high`）\n"
                    "• `/model ne` 或 `/model ne medium`（Gemini 4 Neon，支持 `low`/`medium`/`high`/`xhigh`）\n"
                    "• `/model ca` / `/model hy`（Gemini 4 Carbon / Hydrogen）\n"
                    "• `/model opus` / `/model sonnet`（Claude Opus / Sonnet）\n"
                    "• `/model flash` / `/model pro` / `/model default`"
                )
                return
            target_model = " ".join(parts[1:]).strip()
            session.last_model_label = ""
            if target_model.lower() in ("default", "reset", "auto"):
                session.model_override = None
                await reply(f"✅ 已恢复引擎默认模型（{backend.describe_model(None)}）。")
            else:
                session.model_override = target_model
                await reply(
                    f"✅ 已切换目标模型为：`{target_model}`（预计：{backend.describe_model(target_model)}）。\n"
                    "实际执行模型会在每条回复末尾实时标注。"
                )
            return

        if cmd == "/status":
            running = bool(session.active_task and not session.active_task.done())
            state = f"执行中（{session.active_prompt[:20]}...）" if running else "空闲"
            turns = len(session.history) // 2
            queued = len(session.queued_texts) + len(session.queued_attachments)
            backend = self.backends[session.backend_name]
            model_desc = session.last_model_label or backend.describe_model(session.model_override)
            await reply(
                f"📊 会话状态\n"
                f"• 会话 ID：`{session.session_id}`\n"
                f"• 当前引擎：`{session.backend_name}`\n"
                f"• 当前模型：{model_desc}\n"
                f"• 已完成轮次：{turns}\n"
                f"• 队列待处理：{queued}\n"
                f"• 任务状态：{state}"
            )
            return

        if cmd == "/help":
            await reply(
                "📖 微信 IM × AI Agent 指令说明\n"
                "• 直接发消息 / 图片 / 语音：自动合并连发内容并保持多轮上下文\n"
                "• `/new`：新建会话并清空历史上下文\n"
                "• `/stop`：立即停止当前正在执行的任务\n"
                "• `/model <name>`：实时切换模型（如 `he` / `ne` / `ca` / `hy` / `pro` / `flash`）\n"
                "• `/backend <name>`：切换 AI 引擎（antigravity / openai / mock）\n"
                "• `/status`：查看当前会话、模型与引擎状态"
            )
            return

        await reply(f"❓ 未知指令 `{cmd}`，发送 `/help` 查看支持的指令。")

    @staticmethod
    async def _typing_heartbeat(on_typing: TypingCallback) -> None:
        """Keep WeChat '对方正在输入…' active while the AI task is running."""
        try:
            while True:
                try:
                    await on_typing(True)
                except Exception as exc:
                    logger.debug("send_typing heartbeat failed: %s", exc)
                await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            try:
                await on_typing(False)
            except Exception:
                pass
            raise

    async def _run_agent_turn(
        self,
        session: UserSession,
        prompt: str,
        attachments: list[MediaAttachment],
        reply: ReplyCallback,
        reply_image: ImageReplyCallback | None = None,
        on_typing: TypingCallback | None = None,
    ) -> None:
        backend = self.backends[session.backend_name]
        typing_task: asyncio.Task[None] | None = None
        if on_typing is not None:
            typing_task = asyncio.create_task(self._typing_heartbeat(on_typing))

        try:
            result = await backend.run_with_meta(
                session_id=session.session_id,
                prompt=prompt,
                history=list(session.history),
                attachments=attachments,
                model_override=session.model_override,
            )
            answer = result.text
            model_label = result.model_label or backend.describe_model(session.model_override)
            session.last_model_label = model_label

            session.history.append(
                ChatMessage(role="user", content=prompt, attachments=attachments)
            )
            session.history.append(ChatMessage(role="assistant", content=answer))

            # Smart math image rendering: when reply has complex formulas, render a crisp PNG
            if (
                self.math_image_enabled
                and self.render_math_dir is not None
                and reply_image is not None
                and has_complex_math(answer)
            ):
                try:
                    footer = f"WeChat Agent Bridge · {model_label}"
                    png_path = await render_markdown_math_to_png(
                        answer,
                        self.render_math_dir,
                        footer_text=footer,
                    )
                    await reply_image(png_path, answer)
                    return
                except Exception as exc:
                    logger.warning("Math image render/send failed, falling back to text: %s", exc)

            formatted = format_for_wechat(answer)
            if self.show_model_badge and model_label:
                formatted = f"{formatted}\n\n—— {model_label}"
            await reply(formatted)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await reply(f"❌ 执行任务时发生错误：{exc}")
        finally:
            if typing_task and not typing_task.done():
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError:
                    pass

            session.active_prompt = ""
            if session.active_task is asyncio.current_task():
                session.active_task = None

            # Automatically drain queued messages that arrived during execution
            if (session.queued_texts or session.queued_attachments) and session.queued_reply is not None:
                next_prompt = "\n".join(session.queued_texts).strip() or "[用户发送了媒体消息]"
                next_media = list(session.queued_attachments)
                next_reply = session.queued_reply
                next_reply_image = session.queued_reply_image
                next_typing = session.queued_typing
                session.queued_texts.clear()
                session.queued_attachments.clear()
                session.queued_reply = None
                session.queued_reply_image = None
                session.queued_typing = None
                self._launch_turn(
                    session,
                    next_prompt,
                    next_media,
                    next_reply,
                    next_reply_image,
                    next_typing,
                )
