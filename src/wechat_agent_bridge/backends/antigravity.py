"""Local Antigravity CLI (`agy`) backend with cooperative cancellation."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from .base import AgentBackend, ChatMessage


class AntigravityBackend(AgentBackend):
    """Invokes local Antigravity CLI (`agy`) as a subprocess.

    When `/stop` cancels the asyncio Task, the spawned CLI process is terminated
    immediately so no orphan background process remains.
    """

    name = "antigravity"

    def __init__(
        self,
        cli_path: str = "agy",
        workdir: str = "",
        timeout_seconds: int = 300,
    ) -> None:
        self.cli_path = cli_path
        self.workdir = workdir
        self.timeout_seconds = timeout_seconds

    def _resolve_binary(self) -> str | None:
        if Path(self.cli_path).is_file():
            return self.cli_path
        return shutil.which(self.cli_path)

    def health_summary(self) -> str:
        resolved = self._resolve_binary()
        if resolved:
            return f"antigravity: ready ({resolved})"
        return f"antigravity: CLI '{self.cli_path}' 未在 PATH 中找到（可安装 agy 或使用 /backend openai）"

    async def run(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
    ) -> str:
        binary = self._resolve_binary()
        if not binary:
            return (
                f"⚠️ 未找到本地 Antigravity CLI（`{self.cli_path}`）。\n"
                "请在 `.env` 中配置 `AGY_CLI_PATH`，或直接发送 `/backend openai` / `/backend mock` 切换引擎。"
            )

        # Build a concise context wrapper so multi-turn follow-ups stay coherent
        context_lines: list[str] = []
        recent = history[-6:]
        if recent:
            context_lines.append("【本会话最近上下文】")
            for msg in recent:
                speaker = "用户" if msg.role == "user" else "助手"
                context_lines.append(f"{speaker}: {msg.content}")
            context_lines.append("【当前新消息】")
        context_lines.append(prompt)
        full_prompt = "\n".join(context_lines)

        proc = await asyncio.create_subprocess_exec(
            binary,
            "-p",
            full_prompt,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workdir or None,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.timeout_seconds,
            )
        except asyncio.CancelledError:
            await self._terminate_process(proc)
            raise
        except asyncio.TimeoutError:
            await self._terminate_process(proc)
            return f"⏱️ Antigravity 任务执行超过 {self.timeout_seconds} 秒，已自动终止。"

        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = err_text or out_text or f"exit code {proc.returncode}"
            return f"❌ Antigravity 执行失败：\n{detail[:1000]}"
        return out_text or "（Antigravity 已执行完成，但未返回文本输出）"

    @staticmethod
    async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
