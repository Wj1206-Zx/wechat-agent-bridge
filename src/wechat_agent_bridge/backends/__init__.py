"""Pluggable AI Agent backends for WeChat Agent Bridge."""

from .antigravity import AntigravityBackend
from .base import AgentBackend, ChatMessage
from .mock import MockBackend
from .openai_compat import OpenAICompatibleBackend

__all__ = [
    "AgentBackend",
    "ChatMessage",
    "AntigravityBackend",
    "OpenAICompatibleBackend",
    "MockBackend",
]
