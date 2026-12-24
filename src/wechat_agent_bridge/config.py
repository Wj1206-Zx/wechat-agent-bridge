"""Configuration and credential persistence for WeChat Agent Bridge."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BackendName = Literal["antigravity", "openai", "mock"]


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bridge_host: str = "127.0.0.1"
    bridge_port: int = 8765

    default_backend: BackendName = "mock"

    # Antigravity CLI / Desktop backend
    agy_cli_path: str = "agy"
    agy_workdir: str = ""
    agy_timeout_seconds: int = 300
    agy_auto_archive_turns: bool = True

    # Local media directory for decrypted WeChat images/voice/stickers
    media_dir: str = "data/media"

    # OpenAI-compatible LLM backend
    llm_api_base: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_system_prompt: str = (
        "你是一个运行在微信私聊中的 AI 助手。日常对话请用简洁清晰的中文回复；"
        "遇到数学、信号与系统、微积分、算法等公式推导时，请放心使用标准 Markdown 与 LaTeX（$...$ 和 $$...$$），"
        "系统会自动将整篇解答渲染成高清公式图片发给微信用户。"
    )

    # WeChat iLink Bot protocol
    ilink_base_url: str = "https://ilinkai.weixin.qq.com"
    ilink_channel_version: str = "1.0.3"
    ilink_poll_timeout_seconds: int = 40
    allow_from: str = ""
    credentials_file: str = "data/credentials.json"
    sessions_file: str = "data/sessions.json"
    max_persisted_history: int = 20
    math_image_enabled: bool = True
    math_page_max_height: int = 2400
    progress_initial_delay_seconds: float = 18.0
    progress_interval_seconds: float = 25.0

    def allowed_users(self, bound_user_id: str | None = None) -> set[str]:
        """Return the set of allowed WeChat user IDs.

        When `ALLOW_FROM` is unset, defaults to only the bound account owner
        to prevent unauthorized users from triggering local agent tasks.
        """
        raw = [item.strip() for item in self.allow_from.split(",") if item.strip()]
        if raw:
            return set(raw)
        if bound_user_id:
            return {bound_user_id}
        return set()


class BotCredentials(BaseModel):
    """Persisted iLink Bot credentials returned after QR confirmation."""

    bot_token: str
    ilink_bot_id: str = ""
    ilink_user_id: str = ""
    base_url: str = "https://ilinkai.weixin.qq.com"
    get_updates_buf: str = ""
    extra: dict[str, str] = Field(default_factory=dict)


def load_credentials(path: Path) -> BotCredentials | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return BotCredentials.model_validate(data)
    except Exception:
        return None


def save_credentials(path: Path, creds: BotCredentials) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        creds.model_dump_json(indent=2, exclude_none=True),
        encoding="utf-8",
    )


def clear_credentials(path: Path) -> None:
    if path.exists():
        path.unlink()
