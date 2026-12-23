"""Async client for Tencent's official WeChat iLink Bot protocol.

Endpoints covered:
- GET  /ilink/bot/get_bot_qrcode?bot_type=3
- GET  /ilink/bot/get_qrcode_status?qrcode=<token>
- POST /ilink/bot/getupdates
- POST /ilink/bot/sendmessage
"""

from __future__ import annotations

import base64
import io
import random
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import qrcode
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from qrcode.image.svg import SvgPathImage

from .backends.base import MediaAttachment

WECHAT_CDN_DOWNLOAD_URL = "https://novac2c.cdn.weixin.qq.com/c2c/download"


def decrypt_aes128_ecb(ciphertext: bytes, aes_key_b64: str) -> bytes:
    """Decrypt Tencent CDN media payload using AES-128-ECB + PKCS7 unpadding."""
    key = base64.b64decode(aes_key_b64)
    if len(key) not in (16, 24, 32):
        # Some iLink payloads encode the 16-byte key as 32-char hex inside base64
        try:
            key = bytes.fromhex(key.decode("ascii"))
        except Exception as exc:
            raise ValueError(f"Unsupported AES key length: {len(key)}") from exc
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def sniff_media_format(data: bytes, fallback_ext: str = ".bin") -> tuple[str, str]:
    """Detect common image/audio file extension and MIME type from magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        return ".silk", "audio/silk"
    if data.startswith(b"OggS"):
        return ".ogg", "audio/ogg"
    if data.startswith(b"ID3") or data.startswith(b"\xff\xfb"):
        return ".mp3", "audio/mpeg"
    return fallback_ext, "application/octet-stream"


def generate_wechat_uin() -> str:
    """Generate a base64-encoded random uint32 string for X-WECHAT-UIN."""
    u32 = random.randint(1, 0xFFFFFFFF)
    return base64.b64encode(str(u32).encode("ascii")).decode("ascii")


def render_qr_svg_data_uri(content: str) -> str:
    """Render a QR payload locally as an inline SVG data URI (no external CDN)."""
    img = qrcode.make(content, image_factory=SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


def split_message_chunks(text: str, max_chars: int = 1800) -> list[str]:
    """Split long replies into WeChat-friendly chunks along line boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in cleaned.splitlines(keepends=True):
        if len(line) > max_chars:
            if current:
                chunks.append("".join(current).strip())
                current, current_len = [], 0
            for idx in range(0, len(line), max_chars):
                part = line[idx : idx + max_chars].strip()
                if part:
                    chunks.append(part)
            continue

        if current_len + len(line) > max_chars and current:
            chunks.append("".join(current).strip())
            current, current_len = [], 0
        current.append(line)
        current_len += len(line)

    if current:
        tail = "".join(current).strip()
        if tail:
            chunks.append(tail)
    return chunks


@dataclass(slots=True)
class QRCodeSession:
    qrcode: str
    qrcode_img_content: str
    qr_svg_data_uri: str


@dataclass(slots=True)
class QRStatusResult:
    status: str  # wait | scaned | confirmed | expired | unknown
    bot_token: str = ""
    ilink_bot_id: str = ""
    ilink_user_id: str = ""
    base_url: str = ""


@dataclass(slots=True)
class IncomingMessage:
    from_user_id: str
    text: str
    context_token: str
    message_id: str = ""
    attachments: list[MediaAttachment] = field(default_factory=list)
    raw: dict[str, Any] | None = None


@dataclass(slots=True)
class UpdatesBatch:
    messages: list[IncomingMessage]
    next_buf: str
    raw: dict[str, Any]


class ILinkClient:
    """Async HTTP client implementing the WeChat iLink Bot protocol."""

    def __init__(
        self,
        base_url: str = "https://ilinkai.weixin.qq.com",
        channel_version: str = "1.0.3",
        bot_token: str = "",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.channel_version = channel_version
        self.bot_token = bot_token
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=45.0)

    async def reset_connection_pool(self) -> None:
        """Rebuild the underlying httpx client after network/proxy disruptions."""
        if self._owns_client:
            await self._client.aclose()
            self._client = httpx.AsyncClient(timeout=45.0)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def build_headers(self, require_auth: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "X-WECHAT-UIN": generate_wechat_uin(),
        }
        if require_auth:
            if not self.bot_token:
                raise ValueError("bot_token is required for authenticated iLink calls")
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["Authorization"] = f"Bearer {self.bot_token}"
        return headers

    async def get_bot_qrcode(self, bot_type: int = 3) -> QRCodeSession:
        resp = await self._client.get(
            f"{self.base_url}/ilink/bot/get_bot_qrcode",
            params={"bot_type": bot_type},
            headers=self.build_headers(require_auth=False),
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        qr_token = str(data.get("qrcode", ""))
        qr_content = str(data.get("qrcode_img_content", ""))
        if not qr_token or not qr_content:
            raise RuntimeError(f"Unexpected get_bot_qrcode payload: {data}")
        return QRCodeSession(
            qrcode=qr_token,
            qrcode_img_content=qr_content,
            qr_svg_data_uri=render_qr_svg_data_uri(qr_content),
        )

    async def get_qrcode_status(self, qrcode_token: str) -> QRStatusResult:
        resp = await self._client.get(
            f"{self.base_url}/ilink/bot/get_qrcode_status",
            params={"qrcode": qrcode_token},
            headers=self.build_headers(require_auth=False),
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return QRStatusResult(
            status=str(data.get("status", "unknown")),
            bot_token=str(data.get("bot_token", "")),
            ilink_bot_id=str(data.get("ilink_bot_id", "")),
            ilink_user_id=str(data.get("ilink_user_id", "")),
            base_url=str(data.get("baseurl") or data.get("base_url") or self.base_url),
        )

    async def get_updates(
        self,
        get_updates_buf: str = "",
        timeout: float = 40.0,
    ) -> UpdatesBatch:
        payload = {
            "get_updates_buf": get_updates_buf,
            "base_info": {"channel_version": self.channel_version},
        }
        resp = await self._client.post(
            f"{self.base_url}/ilink/bot/getupdates",
            json=payload,
            headers=self.build_headers(require_auth=True),
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        next_buf = str(data.get("get_updates_buf", get_updates_buf))
        messages = self._parse_messages(data)
        return UpdatesBatch(messages=messages, next_buf=next_buf, raw=data)

    async def send_text_message(
        self,
        to_user_id: str,
        context_token: str,
        text: str,
    ) -> list[dict[str, Any]]:
        """Send text back to the same WeChat chat, chunking long replies safely."""
        results: list[dict[str, Any]] = []
        for chunk in split_message_chunks(text):
            payload = {
                "msg": {
                    "from_user_id": "",
                    "to_user_id": to_user_id,
                    "client_id": str(uuid.uuid4()),
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": context_token,
                    "item_list": [
                        {
                            "type": 1,
                            "text_item": {"text": chunk},
                        }
                    ],
                },
                "base_info": {"channel_version": self.channel_version},
            }
            resp = await self._client.post(
                f"{self.base_url}/ilink/bot/sendmessage",
                json=payload,
                headers=self.build_headers(require_auth=True),
                timeout=20.0,
            )
            resp.raise_for_status()
            results.append(resp.json())
        return results

    async def download_media_attachment(
        self,
        attachment: MediaAttachment,
        dest_dir: Path,
        prefix: str = "media",
    ) -> MediaAttachment:
        """Download (and AES-128-ECB decrypt if encrypted) a WeChat media item."""
        raw_bytes: bytes | None = None
        if attachment.encrypt_query_param:
            resp = await self._client.get(
                WECHAT_CDN_DOWNLOAD_URL,
                params={"encrypted_query_param": attachment.encrypt_query_param},
                timeout=30.0,
            )
            resp.raise_for_status()
            raw_bytes = resp.content
            if attachment.aes_key:
                raw_bytes = decrypt_aes128_ecb(raw_bytes, attachment.aes_key)
        elif attachment.cdn_url:
            resp = await self._client.get(attachment.cdn_url, timeout=30.0)
            resp.raise_for_status()
            raw_bytes = resp.content

        if raw_bytes is None:
            return attachment

        dest_dir.mkdir(parents=True, exist_ok=True)
        fallback_ext = Path(attachment.filename).suffix if attachment.filename else ".bin"
        ext, mime = sniff_media_format(raw_bytes, fallback_ext=fallback_ext)
        safe_name = f"{prefix}_{uuid.uuid4().hex[:8]}{ext}"
        target = dest_dir / safe_name
        target.write_bytes(raw_bytes)
        attachment.local_path = str(target)
        if not attachment.mime_type or attachment.mime_type == "application/octet-stream":
            attachment.mime_type = mime
        return attachment

    @staticmethod
    def _parse_messages(data: dict[str, Any]) -> list[IncomingMessage]:
        raw_list = data.get("msgs") or data.get("msg_list") or []
        parsed: list[IncomingMessage] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            # Ignore bot-echoed outgoing messages (message_type == 2)
            if item.get("message_type") == 2:
                continue
            from_user = str(item.get("from_user_id", "")).strip()
            context_token = str(item.get("context_token", "")).strip()
            text_parts: list[str] = []
            attachments: list[MediaAttachment] = []

            for elem in item.get("item_list") or []:
                if not isinstance(elem, dict):
                    continue
                elem_type = elem.get("type")

                # type 1: Text (including built-in WeChat text emojis like [微笑])
                if elem_type == 1 and isinstance(elem.get("text_item"), dict):
                    t = str(elem["text_item"].get("text", "")).strip()
                    if t:
                        text_parts.append(t)

                # type 2: Image (photos & some custom stickers)
                elif elem_type == 2 and isinstance(elem.get("image_item"), dict):
                    img = elem["image_item"]
                    media = img.get("media") if isinstance(img.get("media"), dict) else {}
                    attachments.append(
                        MediaAttachment(
                            kind="image",
                            mime_type="image/jpeg",
                            encrypt_query_param=str(media.get("encrypt_query_param", "")),
                            aes_key=str(media.get("aes_key", "")),
                            cdn_url=str(img.get("url") or media.get("url") or ""),
                        )
                    )
                    text_parts.append("[用户发送了一张微信图片]")

                # type 3: Voice (with optional Tencent ASR text)
                elif elem_type == 3 and isinstance(elem.get("voice_item"), dict):
                    voice = elem["voice_item"]
                    media = voice.get("media") if isinstance(voice.get("media"), dict) else {}
                    transcript = str(voice.get("text", "")).strip()
                    attachments.append(
                        MediaAttachment(
                            kind="voice",
                            mime_type="audio/silk",
                            transcript=transcript,
                            encrypt_query_param=str(media.get("encrypt_query_param", "")),
                            aes_key=str(media.get("aes_key", "")),
                        )
                    )
                    if transcript:
                        text_parts.append(f"[微信语音转文字] {transcript}")
                    else:
                        text_parts.append("[用户发送了一条微信语音（未附带转写文本）]")

                # type 4: File attachment
                elif elem_type == 4 and isinstance(elem.get("file_item"), dict):
                    fitem = elem["file_item"]
                    media = fitem.get("media") if isinstance(fitem.get("media"), dict) else {}
                    fname = str(fitem.get("file_name", "attachment.bin"))
                    attachments.append(
                        MediaAttachment(
                            kind="file",
                            filename=fname,
                            encrypt_query_param=str(media.get("encrypt_query_param", "")),
                            aes_key=str(media.get("aes_key", "")),
                        )
                    )
                    text_parts.append(f"[用户发送了文件：{fname}]")

                # Stickers / custom emojis (emoji_item / sticker_item)
                elif isinstance(elem.get("emoji_item"), dict) or isinstance(elem.get("sticker_item"), dict):
                    sticker = elem.get("emoji_item") or elem.get("sticker_item") or {}
                    media = sticker.get("media") if isinstance(sticker.get("media"), dict) else {}
                    desc = str(sticker.get("desc") or sticker.get("title") or "").strip()
                    attachments.append(
                        MediaAttachment(
                            kind="sticker",
                            mime_type="image/gif",
                            transcript=desc,
                            encrypt_query_param=str(media.get("encrypt_query_param", "")),
                            aes_key=str(media.get("aes_key", "")),
                            cdn_url=str(sticker.get("cdn_url") or sticker.get("url") or ""),
                        )
                    )
                    label = f"[微信表情包：{desc}]" if desc else "[用户发送了一个微信表情包]"
                    text_parts.append(label)

            combined = "\n".join(text_parts).strip()
            if from_user and (combined or attachments):
                parsed.append(
                    IncomingMessage(
                        from_user_id=from_user,
                        text=combined or "[用户发送了媒体消息]",
                        context_token=context_token,
                        message_id=str(item.get("msg_id") or item.get("client_id") or ""),
                        attachments=attachments,
                        raw=item,
                    )
                )
        return parsed
