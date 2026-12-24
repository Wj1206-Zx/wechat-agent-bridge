"""Abstract base interface and multimodal types for AI Agent backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

ProgressCallback = Callable[[str], Awaitable[None]]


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


@dataclass(slots=True)
class BackendReply:
    """Structured backend reply carrying both text and actual model badge."""

    text: str
    model_label: str = ""
    raw_model: str = ""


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
        model_override: str | None = None,
    ) -> str:
        """Execute a user prompt within a session and return the assistant reply.

        Implementations should respect `asyncio.CancelledError` promptly so that
        the `/stop` command can abort running tasks cleanly.
        """

    async def run_with_meta(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment] | None = None,
        model_override: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> BackendReply:
        """Execute a prompt and return text plus model display metadata."""
        _ = on_progress
        text = await self.run(
            session_id=session_id,
            prompt=prompt,
            history=history,
            attachments=attachments,
            model_override=model_override,
        )
        return BackendReply(text=text, model_label=self.describe_model(model_override))

    def describe_model(self, model_override: str | None = None) -> str:
        return f"{self.name} · {model_override}" if model_override else self.name

    def on_session_reset(self, session_id: str) -> None:
        """Optional hook called when `/new` resets a user session."""

    def export_state(self) -> dict[str, Any]:
        """Optional serializable state persisted alongside user sessions."""
        return {}

    def load_state(self, state: dict[str, Any]) -> None:
        """Optional hook to restore persisted backend state on startup."""

    def health_summary(self) -> str:
        return f"{self.name}: ready"
