"""Background bridge service managing QR login, long-polling, and message dispatch."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .backends import AntigravityBackend, MockBackend, OpenAICompatibleBackend
from .config import (
    BotCredentials,
    Settings,
    clear_credentials,
    load_credentials,
    save_credentials,
)
from .ilink_client import ILinkClient, QRCodeSession
from .session_manager import SessionManager

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ActivityEvent:
    timestamp: str
    direction: str  # in | out | system
    user_id: str
    content: str


class BridgeService:
    """Coordinates iLink QR authentication, polling loop, and SessionManager."""

    def __init__(self, settings: Settings, project_root: Path | None = None) -> None:
        self.settings = settings
        self.project_root = project_root or Path.cwd()
        self.credentials_path = (self.project_root / settings.credentials_file).resolve()
        self.sessions_path = (self.project_root / settings.sessions_file).resolve()
        self.media_dir = (self.project_root / settings.media_dir).resolve()
        self.rendered_dir = (self.media_dir / "rendered").resolve()

        self.credentials: BotCredentials | None = load_credentials(self.credentials_path)
        self.ilink = ILinkClient(
            base_url=self.credentials.base_url if self.credentials else settings.ilink_base_url,
            channel_version=settings.ilink_channel_version,
            bot_token=self.credentials.bot_token if self.credentials else "",
        )

        self.openai_backend = OpenAICompatibleBackend(
            api_base=settings.llm_api_base,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            system_prompt=settings.llm_system_prompt,
        )
        self.backends = {
            "antigravity": AntigravityBackend(
                cli_path=settings.agy_cli_path,
                workdir=settings.agy_workdir,
                timeout_seconds=settings.agy_timeout_seconds,
                auto_archive_turns=settings.agy_auto_archive_turns,
            ),
            "openai": self.openai_backend,
            "mock": MockBackend(),
        }

        self.session_manager = SessionManager(
            backends=self.backends,
            default_backend=settings.default_backend,
            allowlist_provider=self._current_allowlist,
            render_math_dir=self.rendered_dir,
            math_image_enabled=settings.math_image_enabled,
            math_page_max_height=settings.math_page_max_height,
            state_file=self.sessions_path,
            max_persisted_history=settings.max_persisted_history,
            progress_initial_delay=settings.progress_initial_delay_seconds,
            progress_interval=settings.progress_interval_seconds,
        )

        self.connection_state: str = "disconnected"  # disconnected | qr_waiting | scanned | connected | error
        self.last_error: str = ""
        self.active_qr: QRCodeSession | None = None
        self.events: deque[ActivityEvent] = deque(maxlen=100)
        self.sandbox_messages: dict[str, list[dict[str, str]]] = {}
        self._seen_message_ids: deque[str] = deque()
        self._seen_message_id_set: set[str] = set()

        self._poll_task: asyncio.Task[None] | None = None
        self._qr_task: asyncio.Task[None] | None = None

    def _current_allowlist(self) -> set[str]:
        bound = self.credentials.ilink_user_id if self.credentials else None
        return self.settings.allowed_users(bound_user_id=bound)

    def _record_event(self, direction: str, user_id: str, content: str) -> None:
        now = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
        self.events.append(
            ActivityEvent(
                timestamp=now,
                direction=direction,
                user_id=user_id,
                content=content,
            )
        )

    async def start(self) -> None:
        """Auto-resume polling if saved iLink credentials already exist."""
        if self.credentials and self.credentials.bot_token:
            self._start_polling_loop()

    async def shutdown(self) -> None:
        for task in (self._poll_task, self._qr_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self.ilink.aclose()
        await self.openai_backend.aclose()

    async def start_qr_login(self) -> QRCodeSession:
        """Request a fresh iLink QR code and begin polling for confirmation."""
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()
            try:
                await self._qr_task
            except asyncio.CancelledError:
                pass

        self.last_error = ""
        qr = await self.ilink.get_bot_qrcode(bot_type=3)
        self.active_qr = qr
        self.connection_state = "qr_waiting"
        self._record_event("system", "wechat", "已生成微信扫码登录二维码，等待手机扫码确认...")
        self._qr_task = asyncio.create_task(self._watch_qr_status(qr.qrcode))
        return qr

    async def disconnect(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self._poll_task = None
        self.credentials = None
        self.ilink.bot_token = ""
        self.active_qr = None
        self.connection_state = "disconnected"
        clear_credentials(self.credentials_path)
        self._record_event("system", "wechat", "已断开个人微信连接并清除本地凭据。")

    async def _watch_qr_status(self, qrcode_token: str) -> None:
        try:
            for _ in range(120):
                status = await self.ilink.get_qrcode_status(qrcode_token)
                if status.status in ("scaned", "scanned"):
                    self.connection_state = "scanned"
                elif status.status == "confirmed" and status.bot_token:
                    creds = BotCredentials(
                        bot_token=status.bot_token,
                        ilink_bot_id=status.ilink_bot_id,
                        ilink_user_id=status.ilink_user_id,
                        base_url=status.base_url or self.settings.ilink_base_url,
                    )
                    self.credentials = creds
                    self.ilink.bot_token = creds.bot_token
                    self.ilink.base_url = creds.base_url.rstrip("/")
                    save_credentials(self.credentials_path, creds)
                    self.active_qr = None
                    self._record_event(
                        "system",
                        creds.ilink_user_id or "wechat",
                        "扫码授权成功，已连接个人微信并启动消息监听。",
                    )
                    self._start_polling_loop()
                    return
                elif status.status == "expired":
                    self.connection_state = "disconnected"
                    self.active_qr = None
                    self._record_event("system", "wechat", "二维码已过期，请重新点击获取。")
                    return
                await asyncio.sleep(2.0)
            self.connection_state = "disconnected"
            self.active_qr = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.connection_state = "error"
            self.last_error = str(exc)
            self._record_event("system", "wechat", f"二维码状态轮询异常：{exc}")

    def _start_polling_loop(self) -> None:
        if self._poll_task and not self._poll_task.done():
            return
        self.connection_state = "connected"
        self._poll_task = asyncio.create_task(self._poll_updates_loop(), name="ilink-poll")

    async def _poll_updates_loop(self) -> None:
        backoff = 1.0
        while True:
            try:
                assert self.credentials is not None
                batch = await self.ilink.get_updates(
                    get_updates_buf=self.credentials.get_updates_buf,
                    timeout=float(self.settings.ilink_poll_timeout_seconds),
                )
                self.connection_state = "connected"
                self.last_error = ""
                backoff = 1.0

                if batch.next_buf != self.credentials.get_updates_buf:
                    self.credentials.get_updates_buf = batch.next_buf
                    save_credentials(self.credentials_path, self.credentials)

                for msg in batch.messages:
                    if msg.message_id:
                        if msg.message_id in self._seen_message_id_set:
                            logger.debug("Skipping duplicate WeChat message_id=%s", msg.message_id)
                            continue
                        self._seen_message_ids.append(msg.message_id)
                        self._seen_message_id_set.add(msg.message_id)
                        while len(self._seen_message_ids) > 256:
                            old_id = self._seen_message_ids.popleft()
                            self._seen_message_id_set.discard(old_id)

                    # Download & decrypt any image / voice / sticker / file attachments
                    downloaded_attachments = []
                    for att in msg.attachments:
                        if att.encrypt_query_param or att.cdn_url:
                            try:
                                att = await self.ilink.download_media_attachment(
                                    att,
                                    dest_dir=self.media_dir,
                                    prefix=att.kind,
                                )
                            except Exception as exc:
                                logger.warning("Media download failed (%s): %s", att.kind, exc)
                        downloaded_attachments.append(att)

                    self._record_event("in", msg.from_user_id, msg.text)

                    async def _reply(
                        reply_text: str,
                        *,
                        uid: str = msg.from_user_id,
                        ctx: str = msg.context_token,
                    ) -> None:
                        self._record_event("out", uid, reply_text)
                        await self.ilink.send_text_message(
                            to_user_id=uid,
                            context_token=ctx,
                            text=reply_text,
                        )

                    async def _reply_image(
                        png_path: Path,
                        _raw_text: str,
                        *,
                        uid: str = msg.from_user_id,
                        ctx: str = msg.context_token,
                    ) -> None:
                        self._record_event("out", uid, f"[已发送高清公式图] {png_path.name}")
                        await self.ilink.send_image_message(
                            to_user_id=uid,
                            context_token=ctx,
                            image_path=png_path,
                        )

                    async def _on_typing(
                        is_typing: bool,
                        *,
                        uid: str = msg.from_user_id,
                        ctx: str = msg.context_token,
                    ) -> None:
                        await self.ilink.send_typing(uid, ctx, typing=is_typing)

                    await self.session_manager.handle_message(
                        user_id=msg.from_user_id,
                        text=msg.text,
                        reply=_reply,
                        attachments=downloaded_attachments,
                        reply_image=_reply_image,
                        on_typing=_on_typing,
                    )
            except asyncio.CancelledError:
                raise
            except httpx.ReadTimeout:
                # Normal for 35-40s long-polling when no new message arrived; reconnect immediately.
                continue
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code in (401, 403):
                    self.connection_state = "disconnected"
                    self.last_error = "微信登录凭据已失效（HTTP 401/403），请重新扫码连接。"
                    self._record_event("system", "wechat", self.last_error)
                    return
                self.last_error = f"HTTP {status_code}: {exc}"
                logger.warning("iLink HTTP error: %s (retry in %.1fs)", exc, backoff)
                self._record_event("system", "wechat", f"长轮询异常（HTTP {status_code}），{backoff:.0f}s 后重连...")
                await self.ilink.reset_connection_pool()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("iLink getupdates error: %s (retry in %.1fs)", exc, backoff)
                self._record_event("system", "wechat", f"网络抖动/连接中断，正在重建连接池（{backoff:.0f}s 后重连）：{exc}")
                await self.ilink.reset_connection_pool()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def handle_sandbox_message(self, user_id: str, text: str) -> None:
        """Local WeChat chat simulator endpoint for instant testing without scanning QR."""
        now = datetime.now().strftime("%H:%M:%S")
        history = self.sandbox_messages.setdefault(user_id, [])
        history.append({"role": "user", "text": text, "time": now})
        self._record_event("in", f"sandbox:{user_id}", text)

        async def _sandbox_reply(reply_text: str) -> None:
            ts = datetime.now().strftime("%H:%M:%S")
            history.append({"role": "assistant", "text": reply_text, "time": ts})
            self._record_event("out", f"sandbox:{user_id}", reply_text)

        async def _sandbox_reply_image(png_path: Path, _raw_text: str) -> None:
            ts = datetime.now().strftime("%H:%M:%S")
            history.append(
                {
                    "role": "assistant",
                    "text": "📐 已生成高清公式排版图（点击可查看大图）：",
                    "image_url": f"/api/rendered/{png_path.name}",
                    "time": ts,
                }
            )
            self._record_event("out", f"sandbox:{user_id}", f"[高清公式图] {png_path.name}")

        # Sandbox bypasses WeChat user allowlist so local demo always works
        orig_provider = self.session_manager._allowlist_provider
        self.session_manager._allowlist_provider = None
        try:
            await self.session_manager.handle_message(
                user_id=f"sandbox:{user_id}",
                text=text,
                reply=_sandbox_reply,
                reply_image=_sandbox_reply_image,
            )
        finally:
            self.session_manager._allowlist_provider = orig_provider

    def get_status_snapshot(self) -> dict[str, Any]:
        sandbox_session = self.session_manager.get_session("sandbox:local-user")
        return {
            "connection_state": self.connection_state,
            "last_error": self.last_error,
            "bound_user_id": self.credentials.ilink_user_id if self.credentials else "",
            "bot_id": self.credentials.ilink_bot_id if self.credentials else "",
            "qr": (
                {
                    "qrcode": self.active_qr.qrcode,
                    "qr_svg_data_uri": self.active_qr.qr_svg_data_uri,
                }
                if self.active_qr
                else None
            ),
            "default_backend": self.settings.default_backend,
            "backends": {
                name: backend.health_summary()
                for name, backend in self.backends.items()
            },
            "sandbox": {
                "session_id": sandbox_session.session_id,
                "backend": sandbox_session.backend_name,
                "running": bool(
                    sandbox_session.active_task and not sandbox_session.active_task.done()
                ),
                "messages": self.sandbox_messages.get("local-user", []),
            },
            "events": [
                {
                    "timestamp": e.timestamp,
                    "direction": e.direction,
                    "user_id": e.user_id,
                    "content": e.content,
                }
                for e in list(self.events)[-30:]
            ],
        }
