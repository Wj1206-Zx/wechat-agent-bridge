"""Abstract base interface for AI Agent backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal


@dataclass(slots=True)
class ChatMessage:
    role: Literal["system", "user", "assistant"]
    content: str


class AgentBackend(ABC):
    """Common interface implemented by all pluggable AI backends."""

    name: str = "base"

    @abstractmethod
    async def run(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
    ) -> str:
        """Execute a user prompt within a session and return the assistant reply.

        Implementations should respect `asyncio.CancelledError` promptly so that
        the `/stop` command can abort running tasks cleanly.
        """

    def health_summary(self) -> str:
        return f"{self.name}: ready"
