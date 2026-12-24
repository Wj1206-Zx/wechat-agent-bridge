"""OpenAI-compatible LLM API backend (OpenAI / Gemini / DeepSeek / Qwen)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import httpx

from .base import AgentBackend, ChatMessage, MediaAttachment


class OpenAICompatibleBackend(AgentBackend):
    """Calls any `/chat/completions` endpoint with multi-turn session history."""

    name = "openai"

    def __init__(
        self,
        api_base: str,
        api_key: str,
        model: str,
        system_prompt: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=120.0)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def health_summary(self) -> str:
        if not self.api_key:
            return f"openai: 未配置 LLM_API_KEY（model={self.model}）"
        return f"openai: ready ({self.model} @ {self.api_base})"

    def describe_model(self, model_override: str | None = None) -> str:
        return f"API · {model_override or self.model}"

    async def run(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment] | None = None,
        model_override: str | None = None,
    ) -> str:
        if not self.api_key:
            return (
                "⚠️ 尚未配置 `LLM_API_KEY`。\n"
                "请在项目根目录 `.env` 中填入 `LLM_API_BASE`、`LLM_API_KEY` 和 `LLM_MODEL` 后重试，"
                "或发送 `/backend mock` 切换到演示模式。"
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt}
        ]
        # Keep the latest 20 messages to bound context size
        for item in history[-20:]:
            messages.append({"role": item.role, "content": item.content})

        image_parts = self._build_image_parts(attachments or [])
        if image_parts:
            user_content: Any = [{"type": "text", "text": prompt}, *image_parts]
        else:
            user_content = prompt
        messages.append({"role": "user", "content": user_content})

        url = f"{self.api_base}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        payload = {
            "model": model_override or self.model,
            "messages": messages,
            "temperature": 0.7,
        }

        resp = await self._client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return "（模型返回内容为空）"
        content = choices[0].get("message", {}).get("content", "")
        return str(content).strip() or "（模型未输出文本）"

    @staticmethod
    def _build_image_parts(attachments: list[MediaAttachment]) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for att in attachments:
            if att.kind not in ("image", "sticker") or not att.local_path:
                continue
            path = Path(att.local_path)
            if not path.is_file():
                continue
            mime = att.mime_type or "image/jpeg"
            b64 = base64.b64encode(path.read_bytes()).decode("ascii")
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                }
            )
        return parts
