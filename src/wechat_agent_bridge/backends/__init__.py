"""Pluggable AI Agent backends for WeChat Agent Bridge."""

from .antigravity import AntigravityBackend
from .base import AgentBackend, BackendReply, ChatMessage, MediaAttachment
from .mock import MockBackend
from .openai_compat import OpenAICompatibleBackend

__all__ = [
    "AgentBackend",
    "BackendReply",
    "ChatMessage",
    "MediaAttachment",
    "AntigravityBackend",
    "OpenAICompatibleBackend",
    "MockBackend",
]
