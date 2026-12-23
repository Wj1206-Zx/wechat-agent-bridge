"""Abstract base interface and multimodal types for AI Agent backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal


@dataclass(slots=True)
class MediaAttachment:
    """Normalized media attachment parsed from WeChat iLink messages."""

    kind: Literal["image", "voice", "sticker", "file"]
    local_path: str = ""
    mime_type: str = ""
    filename: str = ""
    transcript: str = ""  # ASR text for voice or description for sticker/emoji
    encrypt_query_param: str = ""
    aes_key: str = ""
    cdn_url: str = ""


@dataclass(slots=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str
    attachments: list[MediaAttachment] = field(default_factory=list)


class AgentBackend(ABC):
    """Common interface implemented by all pluggable AI backends."""

    name: str = "base"

    @abstractmethod
    async def run(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment] | None = None,
    ) -> str:
        """Execute a user prompt within a session and return the assistant reply.

        Implementations should respect `asyncio.CancelledError` promptly so that
        the `/stop` command can abort running tasks cleanly.
        """

    def on_session_reset(self, session_id: str) -> None:
        """Optional hook called when `/new` resets a user session."""

    def health_summary(self) -> str:
        return f"{self.name}: ready"
