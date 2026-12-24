"""Session management, slash-command routing, allowlist checks, debounce-merge, and queuing."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .backends.base import AgentBackend, ChatMessage, MediaAttachment
from .formatter import format_for_wechat
from .math_renderer import has_complex_math, render_markdown_math_to_pages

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
    active_progress: str = ""
    active_started_at: float = 0.0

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
        math_page_max_height: int = 2400,
        show_model_badge: bool = True,
        state_file: Path | None = None,
        max_persisted_history: int = 20,
        progress_initial_delay: float = 18.0,
        progress_interval: float = 25.0,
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
        self.math_page_max_height = math_page_max_height
        self.show_model_badge = show_model_badge
        self.state_file = state_file
        self.max_persisted_history = max(2, max_persisted_history)
        self.progress_initial_delay = progress_initial_delay
        self.progress_interval = progress_interval
        self._sessions: dict[str, UserSession] = {}
        if self.state_file is not None:
            self._load_state()

    def _load_state(self) -> None:
        if self.state_file is None or not self.state_file.is_file():
            return
        try:
            payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load session state %s: %s", self.state_file, exc)
            return
        if not isinstance(payload, dict):
            return

        raw_sessions = payload.get("sessions")
        if isinstance(raw_sessions, dict):
            for user_id, item in raw_sessions.items():
                if not isinstance(item, dict) or str(user_id).startswith("sandbox:"):
                    continue
                backend_name = str(item.get("backend_name") or self.default_backend)
                if backend_name not in self.backends:
                    backend_name = self.default_backend
                history: list[ChatMessage] = []
                for msg in item.get("history") or []:
                    if not isinstance(msg, dict):
                        continue
                    role = str(msg.get("role") or "")
                    if role not in ("user", "assistant", "system"):
                        continue
                    atts: list[MediaAttachment] = []
                    for att in msg.get("attachments") or []:
                        if not isinstance(att, dict):
                            continue
                        kind = str(att.get("kind") or "")
                        if kind not in ("image", "voice", "sticker", "file"):
                            continue
                        atts.append(
                            MediaAttachment(
                                kind=kind,  # type: ignore[arg-type]
                                local_path=str(att.get("local_path") or ""),
                                mime_type=str(att.get("mime_type") or ""),
                                filename=str(att.get("filename") or ""),
                                transcript=str(att.get("transcript") or ""),
                            )
                        )
                    history.append(
                        ChatMessage(
                            role=role,  # type: ignore[arg-type]
                            content=str(msg.get("content") or ""),
                            attachments=atts,
                        )
                    )
                model_override = item.get("model_override")
                self._sessions[str(user_id)] = UserSession(
                    user_id=str(user_id),
                    session_id=str(item.get("session_id") or uuid.uuid4().hex[:8]),
                    backend_name=backend_name,
                    model_override=str(model_override) if model_override else None,
                    last_model_label=str(item.get("last_model_label") or ""),
                    history=history[-self.max_persisted_history :],
                )

        raw_backend_state = payload.get("backend_state")
        if isinstance(raw_backend_state, dict):
            for name, state in raw_backend_state.items():
                if name in self.backends and isinstance(state, dict):
                    try:
                        self.backends[name].load_state(state)
                    except Exception as exc:
                        logger.warning("Failed to restore backend %s state: %s", name, exc)

    def _save_state(self) -> None:
        if self.state_file is None:
            return
        try:
            sessions_dump: dict[str, Any] = {}
            for uid, sess in self._sessions.items():
                if uid.startswith("sandbox:"):
                    continue
                hist_dump = []
                for msg in sess.history[-self.max_persisted_history :]:
                    hist_dump.append(
                        {
                            "role": msg.role,
                            "content": msg.content,
                            "attachments": [
                                {
                                    "kind": a.kind,
                                    "local_path": a.local_path,
                                    "mime_type": a.mime_type,
                                    "filename": a.filename,
                                    "transcript": a.transcript,
                                }
                                for a in msg.attachments
                            ],
                        }
                    )
                sessions_dump[uid] = {
                    "session_id": sess.session_id,
                    "backend_name": sess.backend_name,
                    "model_override": sess.model_override,
                    "last_model_label": sess.last_model_label,
                    "history": hist_dump,
                }

            backend_state: dict[str, Any] = {}
            for name, backend in self.backends.items():
                exported = backend.export_state()
                if exported:
                    backend_state[name] = exported

            payload = {
                "version": 1,
                "sessions": sessions_dump,
                "backend_state": backend_state,
            }
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_file.with_suffix(f"{self.state_file.suffix}.tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.state_file)
        except Exception as exc:
            logger.warning("Failed to persist session state %s: %s", self.state_file, exc)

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
            self._save_state()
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
            self._save_state()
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
                self._save_state()
                await reply(f"✅ 已恢复引擎默认模型（{backend.describe_model(None)}）。")
            else:
                session.model_override = target_model
                self._save_state()
                await reply(
                    f"✅ 已切换目标模型为：`{target_model}`（预计：{backend.describe_model(target_model)}）。\n"
                    "实际执行模型会在每条回复末尾实时标注。"
                )
            return

        if cmd == "/progress":
            running = bool(session.active_task and not session.active_task.done())
            if not running:
                await reply("ℹ️ 当前没有正在执行的任务。")
                return
            elapsed = max(0, int(time.monotonic() - session.active_started_at)) if session.active_started_at else 0
            stage = session.active_progress or "🧠 正在思考分析中"
            await reply(
                f"⏳ 当前任务进度（已耗时 {elapsed} 秒）\n"
                f"• 提问：{session.active_prompt[:40]}\n"
                f"• 阶段：{stage}"
            )
            return

        if cmd == "/status":
            running = bool(session.active_task and not session.active_task.done())
            if running:
                elapsed = max(0, int(time.monotonic() - session.active_started_at)) if session.active_started_at else 0
                stage = f" · {session.active_progress}" if session.active_progress else ""
                state = f"执行中（已耗时 {elapsed}s{stage}）"
            else:
                state = "空闲"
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
                "• 直接发消息 / 图片 / 语音：自动合并连发内容，多轮上下文与模型偏好自动持久化\n"
                "• `/new`：新建会话并清空历史上下文\n"
                "• `/stop`：立即停止当前正在执行的任务\n"
                "• `/progress`：查看当前长任务的实时执行阶段\n"
                "• `/model <name>`：实时切换模型（如 `he` / `he low` / `ne medium` / `ca` / `hy` / `opus` / `sonnet`）\n"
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

    async def _progress_reporter(
        self,
        session: UserSession,
        reply: ReplyCallback,
    ) -> None:
        """Send throttled progress updates to WeChat for long-running tasks."""
        try:
            await asyncio.sleep(self.progress_initial_delay)
            sent_count = 0
            last_sent_stage = ""
            last_sent_at = 0.0
            max_notices = 3

            while sent_count < max_notices:
                now = time.monotonic()
                elapsed = max(1, int(now - session.active_started_at)) if session.active_started_at else int(self.progress_initial_delay)
                stage = session.active_progress or "🧠 正在思考分析中"
                should_send = (
                    sent_count == 0
                    or stage != last_sent_stage
                    or (now - last_sent_at) >= max(45.0, self.progress_interval * 1.8)
                )
                if should_send:
                    try:
                        await reply(f"⏳ 正在处理中（已耗时 {elapsed} 秒）：{stage}")
                        sent_count += 1
                        last_sent_stage = stage
                        last_sent_at = now
                    except Exception as exc:
                        logger.debug("Progress reply failed: %s", exc)
                if sent_count >= max_notices:
                    break
                await asyncio.sleep(max(1.0, self.progress_interval))
        except asyncio.CancelledError:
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
        session.active_started_at = time.monotonic()
        session.active_progress = "🧠 正在思考分析中"

        typing_task: asyncio.Task[None] | None = None
        if on_typing is not None:
            typing_task = asyncio.create_task(self._typing_heartbeat(on_typing))

        progress_task: asyncio.Task[None] | None = None
        if self.progress_initial_delay > 0:
            progress_task = asyncio.create_task(self._progress_reporter(session, reply))

        async def _on_progress(stage: str) -> None:
            if stage:
                session.active_progress = stage

        async def _cancel_bg_tasks() -> None:
            for bg in (progress_task, typing_task):
                if bg and not bg.done():
                    bg.cancel()
                    try:
                        await bg
                    except asyncio.CancelledError:
                        pass

        try:
            result = await backend.run_with_meta(
                session_id=session.session_id,
                prompt=prompt,
                history=list(session.history),
                attachments=attachments,
                model_override=session.model_override,
                on_progress=_on_progress,
            )
            # Stop progress notifications before emitting the final answer
            if progress_task and not progress_task.done():
                progress_task.cancel()
                try:
                    await progress_task
                except asyncio.CancelledError:
                    pass

            answer = result.text
            model_label = result.model_label or backend.describe_model(session.model_override)
            session.last_model_label = model_label

            session.history.append(
                ChatMessage(role="user", content=prompt, attachments=attachments)
            )
            session.history.append(ChatMessage(role="assistant", content=answer))
            self._save_state()

            # Smart math image rendering: when reply has complex formulas, render crisp paginated PNGs
            if (
                self.math_image_enabled
                and self.render_math_dir is not None
                and reply_image is not None
                and has_complex_math(answer)
            ):
                try:
                    footer = f"WeChat Agent Bridge · {model_label}"
                    page_paths = await render_markdown_math_to_pages(
                        answer,
                        self.render_math_dir,
                        max_page_height=self.math_page_max_height,
                        footer_text=footer,
                    )
                    for idx, png_path in enumerate(page_paths):
                        await reply_image(png_path, answer)
                        if idx < len(page_paths) - 1:
                            await asyncio.sleep(0.35)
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
            await _cancel_bg_tasks()

            session.active_prompt = ""
            session.active_progress = ""
            session.active_started_at = 0.0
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
