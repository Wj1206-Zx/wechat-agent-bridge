"""Built-in demo backend for zero-config testing of /new, /stop, and multi-turn chat."""

from __future__ import annotations

import asyncio

from .base import AgentBackend, ChatMessage, MediaAttachment


class MockBackend(AgentBackend):
    """Simulates an AI Agent without requiring an API key or external binary.

    Tip: Include the word `慢` or `slow` in your prompt to simulate a 6-second
    long-running task so you can verify `/stop` cancellation in real time.
    """

    name = "mock"

    def __init__(self, normal_delay: float = 0.4, slow_delay: float = 6.0) -> None:
        self.normal_delay = normal_delay
        self.slow_delay = slow_delay

    def describe_model(self, model_override: str | None = None) -> str:
        return f"Mock · {model_override or 'demo'}"

    async def run(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment] | None = None,
        model_override: str | None = None,
    ) -> str:
        delay = (
            self.slow_delay
            if ("慢" in prompt or "slow" in prompt.lower())
            else self.normal_delay
        )
        await asyncio.sleep(delay)
        turn_no = (len(history) // 2) + 1
        att_info = ""
        if attachments:
            kinds = ", ".join(att.kind for att in attachments)
            att_info = f"\n📎 已收到媒体附件：{kinds}"
        return (
            f"🤖 [演示模式 · 会话 {session_id[:6]} · 第 {turn_no} 轮]\n"
            f"已收到你的消息：{prompt}{att_info}\n\n"
            "💡 当前处于零配置演示模式（mock）。你可以：\n"
            "• 继续追问，验证多轮上下文记忆\n"
            "• 发送「慢任务」测试耗时任务，并立刻发 `/stop` 体验任务中断\n"
            "• 发送 `/new` 开启全新会话，或 `/backend openai` / `/backend antigravity` 切换真实引擎"
        )
