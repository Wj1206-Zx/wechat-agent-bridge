"""Local Antigravity backend supporting both Desktop LS API and `agy` CLI."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

import httpx

from .base import AgentBackend, BackendReply, ChatMessage, MediaAttachment

_MODEL_ALIAS_MAP: dict[str, tuple[str, str]] = {
    # alias -> (preferred_model_id, fallback_tier)
    "he": ("gemini-helium", "flash"),
    "helium": ("gemini-helium", "flash"),
    "ne": ("gemini-4-neon", "pro"),
    "neon": ("gemini-4-neon", "pro"),
    "ca": ("gemini-4-carbon", "pro"),
    "carbon": ("gemini-4-carbon", "pro"),
    "hy": ("gemini-4-hydrogen", "flash"),
    "hydrogen": ("gemini-4-hydrogen", "flash"),
    "flash": ("flash", "flash"),
    "flash_lite": ("flash_lite", "flash_lite"),
    "pro": ("pro", "pro"),
}


def format_antigravity_model_label(raw_model: str) -> str:
    """Format a raw Antigravity model ID into a clear badge showing he/ne/ca/hy."""
    m = (raw_model or "").strip()
    if not m:
        return "Antigravity"
    low = m.lower()

    tier = ""
    for suffix in ("xhigh", "extra_high", "high", "medium", "low"):
        if suffix in low:
            tier = "xhigh" if suffix == "extra_high" else suffix
            break

    family = ""
    if "helium" in low:
        family = "Helium (he)"
    elif "neon" in low:
        family = "Neon (ne)"
    elif "carbon" in low:
        family = "Carbon (ca)"
    elif "hydrogen" in low:
        family = "Hydrogen (hy)"
    elif "argon" in low:
        family = "Argon (ar)"

    if family:
        return f"Antigravity · {family}" + (f" · {tier}" if tier else "")
    return f"Antigravity · {m}"


class AntigravityBackend(AgentBackend):
    """Connects to local Antigravity Desktop (ConversationService) or `agy` CLI.

    Priority:
    1. Antigravity Desktop local Language Server (`ANTIGRAVITY_LS_ADDRESS` +
       `ANTIGRAVITY_CSRF_TOKEN`), which is automatically inherited when started
       from Antigravity or as an Antigravity sidecar.
    2. Standalone `agy` CLI binary in `PATH` or `AGY_CLI_PATH`.
    """

    name = "antigravity"

    def __init__(
        self,
        cli_path: str = "agy",
        workdir: str = "",
        timeout_seconds: int = 300,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        app_data_dir: Path | None = None,
        model: str = "flash",
        auto_archive_turns: bool = True,
    ) -> None:
        self.cli_path = cli_path
        self.workdir = workdir
        self.timeout_seconds = timeout_seconds
        self.ls_address = ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        self.csrf_token = csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        self.app_data_dir = app_data_dir or (Path.home() / ".gemini" / "antigravity")
        self.model = model
        self.auto_archive_turns = auto_archive_turns
        # Maps WeChat session_id -> CLI conversation ID for `--resume` reuse
        self._cli_conversations: dict[str, str] = {}

    def on_session_reset(self, session_id: str) -> None:
        self._cli_conversations.pop(session_id, None)

    def _has_desktop_ls(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def _resolve_binary(self) -> str | None:
        if Path(self.cli_path).is_file():
            return self.cli_path
        return shutil.which(self.cli_path)

    def health_summary(self) -> str:
        if self._has_desktop_ls():
            return f"antigravity: ready (Desktop API @ {self.ls_address})"
        resolved = self._resolve_binary()
        if resolved:
            return f"antigravity: ready (CLI @ {resolved})"
        return (
            "antigravity: 未检测到 Desktop API 或 agy CLI"
            "（请在 Antigravity 内启动本服务，或安装 agy CLI）"
        )

    def describe_model(self, model_override: str | None = None) -> str:
        target = (model_override or self.model or "flash").strip()
        resolved, _ = self._resolve_model_target(target)
        return format_antigravity_model_label(resolved)

    @staticmethod
    def _resolve_model_target(requested: str) -> tuple[str, str]:
        key = requested.strip().lower()
        if key in _MODEL_ALIAS_MAP:
            return _MODEL_ALIAS_MAP[key]
        return requested.strip(), "flash"

    async def run(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment] | None = None,
        model_override: str | None = None,
    ) -> str:
        reply = await self.run_with_meta(
            session_id=session_id,
            prompt=prompt,
            history=history,
            attachments=attachments,
            model_override=model_override,
        )
        return reply.text

    async def run_with_meta(
        self,
        session_id: str,
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment] | None = None,
        model_override: str | None = None,
    ) -> BackendReply:
        full_prompt = self._build_context_prompt(prompt, history, attachments or [])
        target_model = (model_override or self.model or "flash").strip()
        if self._has_desktop_ls():
            return await self._run_via_desktop_ls(session_id, full_prompt, target_model)
        binary = self._resolve_binary()
        if binary:
            text = await self._run_via_cli(session_id, binary, prompt, full_prompt)
            return BackendReply(
                text=text,
                model_label=format_antigravity_model_label(target_model),
                raw_model=target_model,
            )
        return BackendReply(
            text=(
                "⚠️ 未连接到本地 Antigravity（未检测到 Desktop API 环境变量，也未找到 `agy` CLI）。\n"
                "• 方式 1：在 Antigravity 内启动本服务（自动继承本地连接）\n"
                "• 方式 2：发送 `/backend openai` 使用通用大模型 API，或 `/backend mock` 演示模式"
            ),
            model_label="Antigravity",
        )

    @staticmethod
    def _build_context_prompt(
        prompt: str,
        history: list[ChatMessage],
        attachments: list[MediaAttachment],
    ) -> str:
        context_lines: list[str] = []
        recent = history[-8:]
        historical_media: list[MediaAttachment] = []
        if recent:
            context_lines.append("【本微信会话历史上下文（请延续此会话，不要重复自我介绍）】")
            for msg in recent:
                speaker = "用户" if msg.role == "user" else "助手"
                att_note = ""
                if msg.attachments:
                    paths = [a.local_path for a in msg.attachments if a.local_path]
                    if paths:
                        att_note = f" (附带本地文件: {', '.join(paths)})"
                    historical_media.extend(msg.attachments)
                context_lines.append(f"{speaker}: {msg.content}{att_note}")
            context_lines.append("【当前新消息】")
        context_lines.append(prompt)

        # Include current attachments plus any recent historical media so follow-ups like
        # "上面照片里那个题咋做" can still read the image directly!
        all_media: list[MediaAttachment] = []
        seen_paths: set[str] = set()
        for att in [*attachments, *historical_media[-3:]]:
            key = att.local_path or att.transcript
            if key and key not in seen_paths:
                seen_paths.add(key)
                all_media.append(att)

        media_notes: list[str] = []
        for att in all_media:
            if att.local_path:
                media_notes.append(
                    f"- [{att.kind}] 本地文件绝对路径：`{att.local_path}`"
                )
            elif att.transcript:
                media_notes.append(f"- [{att.kind}] 内容：{att.transcript}")
        if media_notes:
            context_lines.append(
                "【附带的微信媒体文件（重要：请务必先调用 read_file 工具直接读取上述绝对路径的图片/文件内容，看清画面或题目后再作答）】"
            )
            context_lines.extend(media_notes)
        context_lines.append(
            "【微信回复格式要求】日常文字对话请保持简洁清晰；"
            "如果回复涉及数学、信号与系统、微积分、矩阵等复杂公式推导，请直接使用标准 Markdown 与 LaTeX 语法（行内 $...$、块级 $$...$$），"
            "系统会自动将整篇解答渲染为高清公式图片发送到微信。"
        )
        return "\n".join(context_lines)

    async def _run_via_desktop_ls(
        self,
        session_id: str,
        full_prompt: str,
        requested_model: str,
    ) -> BackendReply:
        base = f"http://{self.ls_address}/product.v1.ConversationService"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        preferred_model, fallback_tier = self._resolve_model_target(requested_model)
        project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "")

        def _make_create_body(model_name: str) -> dict[str, Any]:
            body: dict[str, Any] = {
                "title": f"WeChat [{session_id[:6]}]",
                "model": model_name,
                "tags": ["wechat-bridge"],
                "prompt": [{"text": full_prompt}],
            }
            if project_id:
                body["projectId"] = project_id
            return body

        # Bypass any local HTTP proxy when talking to loopback Language Server
        async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
            resp = await client.post(
                f"{base}/CreateConversation",
                headers=headers,
                json=_make_create_body(preferred_model),
            )
            if resp.status_code >= 400 and preferred_model != fallback_tier:
                resp = await client.post(
                    f"{base}/CreateConversation",
                    headers=headers,
                    json=_make_create_body(fallback_tier),
                )
            resp.raise_for_status()
            conv = resp.json().get("conversation") or {}
            conv_id = str(conv.get("id", "")).strip()
            if not conv_id:
                return BackendReply(
                    text="❌ Antigravity Desktop 未返回会话 ID。",
                    model_label=format_antigravity_model_label(preferred_model),
                )

            elapsed = 0.0
            poll_interval = 1.0
            while elapsed < self.timeout_seconds:
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval
                st_resp = await client.post(
                    f"{base}/GetConversation",
                    headers=headers,
                    json={"conversationId": conv_id},
                )
                st_resp.raise_for_status()
                state = st_resp.json().get("state") or {}
                run_state = str(state.get("runState", ""))
                if run_state == "RUN_STATE_IDLE":
                    break
            else:
                return BackendReply(
                    text=f"⏱️ Antigravity 任务执行超过 {self.timeout_seconds} 秒，请在桌面端查看会话 {conv_id[:8]}。",
                    model_label=format_antigravity_model_label(preferred_model),
                )

            if self.auto_archive_turns:
                try:
                    await client.post(
                        f"{base}/UpdateConversation",
                        headers=headers,
                        json={
                            "conversationId": conv_id,
                            "annotations": {"archived": True},
                        },
                    )
                except Exception:
                    pass

        reply_text, actual_model = self._read_last_assistant_reply(conv_id)
        label = format_antigravity_model_label(actual_model or preferred_model)
        if reply_text:
            return BackendReply(text=reply_text, model_label=label, raw_model=actual_model or preferred_model)
        return BackendReply(
            text=f"✅ Antigravity 已完成任务（会话 {conv_id[:8]}），但未读取到文本输出，请在桌面端查看。",
            model_label=label,
            raw_model=actual_model or preferred_model,
        )

    def _read_last_assistant_reply(self, conv_id: str) -> tuple[str, str]:
        transcript = (
            self.app_data_dir
            / "brain"
            / conv_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if not transcript.exists():
            return "", ""
        last_content = ""
        last_model = ""
        try:
            for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("type") == "PLANNER_RESPONSE":
                    if entry.get("model"):
                        last_model = str(entry["model"]).strip()
                    if entry.get("content"):
                        last_content = str(entry["content"]).strip()
        except Exception:
            return "", ""
        return last_content, last_model

    async def _run_via_cli(
        self,
        session_id: str,
        binary: str,
        raw_prompt: str,
        full_prompt: str,
    ) -> str:
        existing_conv = self._cli_conversations.get(session_id)
        if existing_conv:
            cmd = [binary, "--resume", existing_conv, "-p", raw_prompt]
        else:
            cmd = [binary, "-p", full_prompt]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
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
